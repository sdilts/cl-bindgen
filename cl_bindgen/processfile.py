import sys
import os.path
import errno
import io
import itertools
import typing
import re
from enum import Enum
import dataclasses
from dataclasses import dataclass
import cl_bindgen.macro_util as macro_util
import cl_bindgen.logging as logging
from cl_bindgen.exception import ProcessingError

import clang.cindex as clang
from clang.cindex import TypeKind, CursorKind

def _lispify_comment(comment):
    comment = comment.replace('"', '\\"')
    return re.sub(_lispify_comment.doc_decorator_re, '', comment).strip()
_lispify_comment.doc_decorator_re = re.compile("^\s*[*/]* ?",flags=re.MULTILINE)

def _output_comment(cursor, output, before='', after=''):
    comment = cursor.raw_comment
    if comment:
        comment = _lispify_comment(comment)
        output.write(before)
        output.write(f'  "{comment}"')
        output.write(after)

if hasattr(clang.Cursor, 'is_anonymous_record_decl'):
    # This function was added in the llvm-project commit fbcf3cb7fe95d9d420b643ce379f7ee2106a6efc
    # Which will be released in version 20? It's a simple definition though,
    # so you can copy it into your cindex.py file and it should work.
    def _is_anonymous_record_decl(cursor):
        return cursor.is_anonymous_record_decl()
else:
    logging.warn("the version of libclang being used doesn't",
                 "provide a way to detect anonymous records.")
    def _is_anonymous_record_decl(cursor):
        # Clang 19 can give a nameless field its generated type spelling.
        # A named field of an anonymous type still has its own spelling.
        return not cursor.spelling or (cursor.is_anonymous() and
                                       cursor.spelling == cursor.type.spelling)

class ParserException(Exception):

    def __init__(self, filepath, diagnostics):
        self.filepath = filepath
        self.diagnostics = list(diagnostics)
        self.message = self.format_errors()

    def format_errors(self):
        stream = io.StringIO()
        stream.write(self.diagnostics[0].format())
        for diag in self.diagnostics[1:]:
            stream.write('\n')
            stream.write(diag.format())

        return stream.getvalue()

@dataclass
class InlineRule:
    checker: typing.Callable[[str], bool] = dataclasses.field()
    feature: str = dataclasses.field()

@dataclass
class ProcessOptions:
    typedef_manglers: list = dataclasses.field(default_factory=lambda: [])
    enum_manglers: list = dataclasses.field(default_factory=lambda: [])
    type_manglers: list = dataclasses.field(default_factory=lambda: [])
    name_manglers: list = dataclasses.field(default_factory=lambda: [])
    constant_manglers: list = dataclasses.field(default_factory=lambda: [])

    declaim_inline_rules: list = dataclasses.field(default_factory=lambda: [])

    macro_detector: typing.Callable[[str,str,], bool] = dataclasses.field(
        default_factory=lambda: lambda s, n: False)
    expand_pointer_p: typing.Callable[[str], bool] = dataclasses.field(
        default_factory=lambda: lambda s: True)
    return_str_p: typing.Callable[[str], bool] = dataclasses.field(
        default_factory=lambda: lambda s: False)
    enum_constant_p: typing.Callable[[str], bool] = dataclasses.field(
        default_factory=lambda: lambda s: False)

    output: str = dataclasses.field(default_factory=lambda: ":stdout")
    package : str = None
    arguments: list = dataclasses.field(default_factory=lambda: [])
    force: bool = False

    def declaim_inline_p(self, s: str):
        if self.declaim_inline_rules:
            for r in self.declaim_inline_rules:
                expand = r.checker(s)
                if expand:
                    if r.feature:
                        return [True, r.feature]
                    else:
                        return [True, None]
        else:
            return [False, None]

    @staticmethod
    def output_file_from_option(option, open_args):
        """ Open the file specified by `option` """
        if option.output == ":stdout":
            return sys.stdout
        elif option.output == ":stderr":
            return sys.stderr
        else:
            # TODO: try to do something intellegent here to avoid/warn when overwriting files?
            return open(option.output, open_args)

# _ParseData = namedtuple('ParseData', ['skipped_enums', 'skipped_records'])
@dataclass
class _ParseData:
    skipped_names: dict = dataclasses.field(default_factory=dict)
    skipped_records: dict = dataclasses.field(default_factory=dict)
    skipped_enums: dict = dataclasses.field(default_factory=dict)
    found_records: set = dataclasses.field(default_factory=set)

class _ElaboratedType(Enum):
    UNION  = 0
    STRUCT = 1
    ENUM   = 2

def _mangle_string(thing, manglers):
    for mangler in manglers:
        if mangler.can_mangle(thing):
            thing = mangler.mangle(thing)
    return thing

def _declaration_name(cursor):
    # An untagged typedef's name may only be available on its type.
    # For truly anonymous types the type spelling contains a source location.
    if not cursor.spelling and not cursor.is_anonymous():
        return cursor.type.spelling
    return cursor.spelling

def _determine_elaborated_type(type_obj):
    named_type = type_obj.get_named_type()
    named_type_kind = named_type.kind
    if named_type_kind == TypeKind.RECORD:
        type_decl = type_obj.get_declaration()
        if type_decl.kind == CursorKind.UNION_DECL:
            return _ElaboratedType.UNION
        elif type_decl.kind == CursorKind.STRUCT_DECL:
            return _ElaboratedType.STRUCT
        else:
            raise Exception(f"Unknown cursorkind: {type_decl.kind}")
    elif named_type_kind == TypeKind.ENUM:
        return _ElaboratedType.ENUM

def _explicitly_typed_enum_p(decl: clang.Cursor):
    for token in decl.get_tokens():
        if token.spelling == '{':
            break
        elif token.spelling == ':':
            return True
    return False

def _emit_enum_type(decl: clang.Cursor, options: ProcessOptions, location: clang.SourceLocation, name=None):
    if name is not None:
        mangled_name = name
    else:
        mangled_name = _mangle_string(_declaration_name(decl), options.type_manglers)
    # Because the default underlying enum type is dependent on the
    # system and the enum's value, we can't use the underlying type
    # and must use the enum as declared unless the underlying type
    # was explicity set:
    if _explicitly_typed_enum_p(decl):
        enum_type = _cursor_lisp_type_str(decl.enum_type, options, location)
        return f"{mangled_name} #| {enum_type} |#"
    else:
        return f"{mangled_name}"



def _determine_elaborated_field(field, inner_name, output, options, found_records):
    actual_elaborated_type = _determine_elaborated_type(field.type)
    if actual_elaborated_type == _ElaboratedType.ENUM:
        decl = field.type.get_declaration()
        _process_realized_enum(inner_name, decl, output, options, as_constants=True)
        return _emit_enum_type(decl, options, field.location, name=inner_name)
    elif actual_elaborated_type == _ElaboratedType.UNION:
        _process_record(inner_name, actual_elaborated_type, field, output, options, found_records)
        return "(:union " + inner_name + ")"
    elif actual_elaborated_type == _ElaboratedType.STRUCT:
        # struct type
        _process_record(inner_name, actual_elaborated_type, field, output, options, found_records)
        return "(:struct " + inner_name + ")"

def _determine_decl_field(field, inner_name, output, options, found_records):
    cursor_decl = field.type.get_declaration()
    cursor_kind = cursor_decl.kind
    if cursor_kind == CursorKind.UNION_DECL:
        _process_record(inner_name, _ElaboratedType.UNION, field, output, options, found_records)
        return "(:union " + inner_name + ")"
    elif cursor_kind == CursorKind.STRUCT_DECL:
        _process_record(inner_name, _ElaboratedType.STRUCT, field, output, options, found_records)
        return "(:struct " + inner_name + ")"
    else:
        raise Exception(f"Unknown cursor kind {cursor_kind} when realizing field type")

def _should_expand_pointer_type(pointee_type, options):
    return (pointee_type.kind in _cursor_lisp_type_str._builtin_table
            or options.expand_pointer_p(pointee_type.spelling))

def _cursor_typedef_str(type_obj, options):
    type_decl = type_obj.get_declaration()
    # try the known typedefs:
    type_decl_str = type_decl.type.spelling
    known_type = _cursor_lisp_type_str._known_typedefs.get(type_decl_str)
    if known_type:
        return known_type
    else:
        return _mangle_string(type_decl_str, options.typedef_manglers)

def _cursor_lisp_type_str(type_obj, options, location=None, field=False):
    def process_record_type():
        type_decl = type_obj.get_declaration()
        mangled_name = _mangle_string(_declaration_name(type_decl), options.type_manglers)
        if type_decl.kind == CursorKind.UNION_DECL:
            return "(:union " + mangled_name + ")"
        elif type_decl.kind == CursorKind.STRUCT_DECL:
            return "(:struct " + mangled_name + ")"
        else:
            raise ProcessingError("Unknown cursorkind", location)

    assert(isinstance(type_obj, clang.Type))
    kind = type_obj.kind
    known_type = _cursor_lisp_type_str._builtin_table.get(kind)
    if known_type:
        return known_type
    elif kind == TypeKind.TYPEDEF:
        return _cursor_typedef_str(type_obj, options)
    elif kind == TypeKind.POINTER:
        # emit the type of pointer:
        pointee_type = type_obj.get_pointee()
        if pointee_type.kind == TypeKind.FUNCTIONNOPROTO or pointee_type.kind == TypeKind.FUNCTIONPROTO:
            return f":pointer #| function ptr {pointee_type.spelling} |#"
        else:
            pointee_type_str = _cursor_lisp_type_str(pointee_type, options, location)
            if _should_expand_pointer_type(pointee_type, options):
                type_str = "(:pointer " + pointee_type_str + ")"
                return type_str
            else:
                return f':pointer #| {pointee_type_str} |#'
    elif kind == TypeKind.ELABORATED:
        # Either a struct, union, or enum: (any type that looks like "struct foo", "enum foo", etc
        named_type = type_obj.get_named_type()
        named_type_kind = named_type.kind
        if named_type_kind == TypeKind.RECORD:
            return process_record_type()
        elif named_type_kind == TypeKind.ENUM:
            enum_decl = type_obj.get_declaration()
            return _emit_enum_type(enum_decl, options, location)
        elif named_type_kind == TypeKind.TYPEDEF:
            return _cursor_typedef_str(type_obj, options)
    elif kind == TypeKind.RECORD:
        return process_record_type()
    elif kind == TypeKind.INCOMPLETEARRAY:
        elem_type = type_obj.element_type
        return f"(:pointer {_cursor_lisp_type_str(elem_type, options, location)} #| array |#)"
    elif kind == TypeKind.CONSTANTARRAY:
        elem_type = type_obj.element_type
        num_elems = type_obj.element_count
        type_str = _cursor_lisp_type_str(elem_type, options, location)
        if field:
            return f"{type_str} :count {num_elems}"
        else:
            return f":pointer #| {type_str} :count {num_elems} |#"
    elif kind == TypeKind.FUNCTIONPROTO:
        return f":void #| {type_obj.spelling} |#"
    elif kind == TypeKind.FUNCTIONNOPROTO:
        raise ProcessingError("Don't know how to handle type kind FUNCTIONNOPROTO", location)
    elif kind == TypeKind.ENUM:
        enum_decl = type_obj.get_declaration()
        return _emit_enum_type(enum_decl, options, location)

    raise ProcessingError(f"Don't know how to handle type: {type_obj.spelling} {kind}", location)

# This table contains types that don't have to be inferred or otherwise
# built based off of the cursor type
_cursor_lisp_type_str._builtin_table = {
    TypeKind.BOOL       : ":bool",
    TypeKind.DOUBLE     : ":double",
    TypeKind.FLOAT      : ":float",
    TypeKind.INT        : ":int",
    TypeKind.LONG       : ":long",
    TypeKind.LONGDOUBLE : ":long-double",
    TypeKind.LONGLONG   : ":long-long",
    TypeKind.SHORT      : ":short",
    TypeKind.UINT       : ":unsigned-int",
    TypeKind.ULONG      : ":unsigned-long",
    TypeKind.ULONGLONG  : ":unsigned-long-long",
    TypeKind.USHORT     : ":unsigned-short",
    TypeKind.VOID       : ":void",
    # Char types:
    # According to http://clang-developers.42468.n3.nabble.com/CXTypeKind-for-plain-char-td4036902.html,
    # we can ignore signedness for CHAR_U and CHAR_S, but not UCHAR and SCHAR:
    TypeKind.CHAR_U : ":char",
    TypeKind.CHAR_S : ":char",
    TypeKind.SCHAR  : ":signed-char",
    TypeKind.UCHAR  : ":unsigned-char"
}

# There a few typdefs that are known to CFFI that we don't need to manually define:
_cursor_lisp_type_str._known_typedefs = {
    "uint64_t" : ":uint64",
    "uint32_t" : ":uint32",
    "uint16_t" : ":uint16",
    "uint8_t"  : ":uint8",
    "int64_t" : ":int64",
    "int32_t" : ":int32",
    "int16_t" : ":int16",
    "int8_t"  : ":int8",
    "size_t"  : ":size",
    "ssize_t" : ":ssize",
    "uintptr_t" : ":uintptr",
    "intptr_t" : ":intptr",
    "ptrdiff_t" : ":ptrdiff",
    # This one seems to be POSIX, and while it doesn't
    # seem to be outputted correctly, keep it here for
    # documentation.
    "off_t" : ":offset"
}

def _output_unknown_macro_def(spelling, cursor, output):
    logging.warn(f'Could not transform macro {cursor.spelling}', location=cursor.location)
    output.write("#| MACRO_DEFINITION\n")
    output.write(f"(defconstant {spelling} ACTUAL_VALUE_HERE)\n")
    output.write("|#\n\n")

def _process_macro_def(cursor, data, output, options):
    spelling = _mangle_string(cursor.spelling, options.constant_manglers)
    # first token is always the macro name, so we can skip it.
    tokens = [i for i in itertools.islice(cursor.get_tokens(), 1, 3)]
    if len(tokens) > 1:
        _output_unknown_macro_def(spelling, cursor, output)
    elif len(tokens) == 1:
        if tokens[0].kind.name == 'LITERAL':
            try:
                cl_literal = macro_util.convert_literal_token(tokens[0])
                output.write(f"(defconstant {spelling} {cl_literal})\n\n")
            except macro_util.LiteralConversionError:
                logging.error(f"Could not convert C literal `{tokens[0].spelling}` to CL literal")
                _output_unknown_macro_def(spelling, cursor, output)
        else:
            _output_unknown_macro_def(spelling, cursor, output)
    elif not macro_util.is_header_guard(cursor, options.macro_detector):
        _output_unknown_macro_def(spelling, cursor, output)

def _extract_record_fields(name, cursor, text_stream, output, options, found_records):
    this_type = cursor.type
    anon_count = 0
    for field in this_type.get_fields():
        field_name = _mangle_string(field.spelling, options.name_manglers)
        if _is_anonymous_record_decl(field):
            field_name = 'anon-' + str(anon_count)
            anon_count = anon_count + 1
        if field.is_anonymous():
            inner_name = name + '-' + field_name
            if field.type.kind == clang.TypeKind.ELABORATED:
                field_type = _determine_elaborated_field(field, inner_name, output, options, found_records)
            elif field.type.kind == clang.TypeKind.RECORD:
                field_type = _determine_decl_field(field, inner_name, output, options, found_records)
            elif field.type.kind == TypeKind.ENUM:
                field_type = _determine_elaborated_field(field, inner_name, output, options, found_records)
            else:
                raise ProcessingError("Uknown typekind: " + str(field.type.kind),
                                      cursor.location)
        else:
            field_type = _cursor_lisp_type_str(field.type, options, cursor.location, field=True)
        text_stream.write(f"\n  ({field_name} {field_type})")

def _process_record(name, actual_type, cursor, output, options, found_records: set):
    # If we have seen this type before and there are no fields,
    # don't output anything:
    if not cursor.is_definition() and name in found_records:
        # TODO: Duplicate definitions of structs aren't allowed by the spec.
	#  maybe we can detect that? As of version 20, clang doesn't give us an error.
        return
    found_records.add(name)

    text_stream = io.StringIO()
    if actual_type == _ElaboratedType.UNION:
        text_stream.write(f"(cffi:defcunion {name}")
    elif actual_type == _ElaboratedType.STRUCT:
        text_stream.write(f"(cffi:defcstruct {name}")
    else:
        raise ProcessingError(f"Don't know how to handled actual type {actual_type}")

    _output_comment(cursor, text_stream, before='\n',after='')
    if cursor.is_definition():
        _extract_record_fields(name, cursor,text_stream, output, options, found_records)

    text_stream.write(")\n\n")
    output.write(text_stream.getvalue())
    text_stream.close()

def _process_struct_decl(cursor, data: _ParseData, output, options):
    name = _declaration_name(cursor)
    if name:
        mangled_name = _mangle_string(name, options.type_manglers)
        _process_record(mangled_name, _ElaboratedType.STRUCT, cursor, output,
                        options, data.found_records)
    else:
        data.skipped_records[cursor.hash] = (_ElaboratedType.STRUCT, cursor)

def _process_union_decl(cursor, data: _ParseData, output, options):
    name = _declaration_name(cursor)
    if name:
        mangled_name = _mangle_string(name, options.type_manglers)
        _process_record(mangled_name, _ElaboratedType.UNION, cursor, output,
                        options, data.found_records)
    else:
        data.skipped_records[cursor.hash] = (_ElaboratedType.UNION, cursor)

def _process_realized_enum(name, cursor, output, options, as_constants=False):
    if _explicitly_typed_enum_p(cursor):
        type_name = _cursor_lisp_type_str(cursor.enum_type, options, cursor.location)
        output.write(f"(cffi:defcenum ({name} {type_name})")
    else:
        output.write(f"(cffi:defcenum {name}")

    _output_comment(cursor, output, before='\n',after='')

    if as_constants or options.enum_constant_p(name):
        manglers = options.constant_manglers
    else:
        manglers = options.enum_manglers
    for field in cursor.get_children():
        if as_constants:
            name = _mangle_string(field.spelling, manglers)
        else:
            name = _mangle_string(field.spelling, manglers)

        output.write(f"\n  ({name} {field.enum_value})")
    output.write(")\n\n")

def _process_enum_as_constants(cursor, output, options):
    for field in cursor.get_children():
        field_name = _mangle_string(field.spelling, options.constant_manglers)
        output.write(f"(defconstant {field_name} {field.enum_value})\n")
    output.write("\n")

def _process_enum_decl(cursor, data, output, options):
    if cursor.is_anonymous():
        # Emit the enum type as well as its constants so CFFI can use it.
        name = f'anon-enum-{_process_enum_decl.anon_count}'
        _process_enum_decl.anon_count += 1
        data.skipped_names[cursor.hash] = name
        _process_realized_enum(name, cursor, output, options, as_constants=True)
    elif name := _declaration_name(cursor):
        name = _mangle_string(name, options.type_manglers)
        _process_realized_enum(name, cursor, output, options, as_constants=False)
    else:
        data.skipped_enums[cursor.hash] = cursor
_process_enum_decl.anon_count = 0

def _use_string_ret_type(name, ret_type, options):
    kind = ret_type.kind
    if kind == TypeKind.POINTER:
        pointee_type = ret_type.get_pointee()

        if pointee_type.kind == TypeKind.CHAR_S or pointee_type.kind == TypeKind.CHAR_U:
            return options.return_str_p(name)
    return False

def _process_func_decl(cursor, data, output, options):
    name = cursor.spelling
    # mangle function names the same way as typenames:
    mangled_name = _mangle_string(name, options.type_manglers)

    ret_type = cursor.result_type
    if _use_string_ret_type(name, ret_type, options):
        lisp_ret_type = ':string'
    else:
        lisp_ret_type = _cursor_lisp_type_str(ret_type, options, cursor.location)

    [inline, feature] = options.declaim_inline_p(name)
    if inline:
        if feature is not None:
            output.write(
                f'#{feature}\n(declaim (inline {mangled_name}))\n'
            )
        else:
            output.write(f'(declaim (inline {mangled_name}))\n')

    output.write("(cffi:defcfun ")
    if name != mangled_name:
        output.write(f'("{name}" {mangled_name})')
    else:
        output.write(f'"{name}"')
    output.write(f" {lisp_ret_type}")

    _output_comment(cursor, output, before='\n',after='')

    for arg in cursor.get_arguments():
        arg_name = arg.spelling
        if arg_name == "" or arg_name is None:
            arg_name = "unknown"
        else:
            arg_name = arg.spelling

        arg_type_name = _cursor_lisp_type_str(arg.type, options, cursor.location)
        arg_mangled_name = _mangle_string(arg_name, options.name_manglers)

        output.write(f"\n  ({arg_mangled_name} {arg_type_name})")

    output.write(")\n\n")

def _expand_skipped_type(name, s_type, data, output, options):
    """ Expand the skipped type and return its string representation

    If the type has already been expanded, return None
    """
    base_decl = s_type.get_declaration()
    base_decl_hash = base_decl.hash
    if base_decl_hash in data.skipped_names:
        return data.skipped_names[base_decl_hash]
    base_type_name = None
    # Ensure that the type we are typdefing wasn't skipped:
    if base_decl_hash in data.skipped_enums:
        del data.skipped_enums[base_decl_hash]
        base_type_name = name.replace('_', '-') + "-enum"
        _process_realized_enum(base_type_name, base_decl, output, options)
    else:
        decl_type = data.skipped_records.get(base_decl_hash)
        if decl_type:
            del data.skipped_records[base_decl_hash]
            base_type_str = name.replace('_', '-') + "-record"
            _process_record(base_type_str, decl_type[0], base_decl, output, options, data.found_records)
            if decl_type[0] == _ElaboratedType.UNION:
                base_type_name = f"(:union {base_type_str})"
            else:
                base_type_name = f"(:struct {base_type_str})"
    return base_type_name


def _process_typedef_decl(cursor, data, output, options):
    name = cursor.spelling
    underlying_type = cursor.underlying_typedef_type
    base_type_name = _expand_skipped_type(name, underlying_type, data, output, options)
    if not base_type_name:
        base_type_name = _cursor_lisp_type_str(underlying_type, options, cursor.location)
    mangled_name = _mangle_string(cursor.spelling,
                                                     options.typedef_manglers)
    output.write(f"(cffi:defctype {mangled_name} {base_type_name})\n\n")

def _no_op(cursor, data, output, options):
    pass

def _process_var_decl(cursor, data, output, options):
    name = cursor.spelling
    underlying_type = cursor.type
    base_type_name = _expand_skipped_type(name, underlying_type, data, output, options)
    if not base_type_name:
        base_type_name = _cursor_lisp_type_str(underlying_type, options, cursor.location)
    if underlying_type.is_const_qualified():
        mangled_name = _mangle_string(name, options.constant_manglers)
        output.write(f'(cffi:defcvar ("{cursor.spelling}" {mangled_name} :read-only t) {base_type_name}')
    else:
        mangled_name = _mangle_string(name, options.name_manglers)
        output.write(f'(cffi:defcvar ("{cursor.spelling}" {mangled_name}) {base_type_name}')
    _output_comment(cursor, output, before='\n',after='')
    output.write(')\n\n')


def _unrecognized_cursorkind(cursor):
    logging.warn(f'Not processing {cursor.kind}', location=cursor.location, end='\n\n')

def _process_file(filepath, output, options, found_records):
    if os.path.isdir(filepath):
        raise IsADirectoryError(errno.EISDIR, filepath)
    elif not os.path.isfile(filepath):
        raise FileNotFoundError(errno.ENOENT, filepath)

    index = clang.Index.create()
    tu = index.parse(filepath, args=options.arguments,
                     options=clang.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD|clang.TranslationUnit.PARSE_SKIP_FUNCTION_BODIES)

    diagnostics = tu.diagnostics
    if diagnostics:
        errors = []
        for diag in diagnostics:
            if not options.force and not diag.severity < clang.Diagnostic.Fatal:
                raise ParserException(filepath, diagnostics)
            errors.append(diag)
        logging.warn(f'WARNING: errors occured while parsing {filepath}.',
                     "This may cause bindings to be generated incorrectly.",
                     *[err.format() for err in errors],
                     sep='\n',
                     end='\n\n')

    root_cursor = tu.cursor
    data = _ParseData(found_records=found_records)

    for child in root_cursor.get_children():
        location = child.location
        if location.file and location.file.name == filepath:
            handler_func = _process_file._visit_table.get(child.kind)
            if handler_func:
                handler_func(child, data, output, options)
            else:
                _unrecognized_cursorkind(child)

    # Once the file has been processed, if there are unused enums, output them as constants:
    for cursor in data.skipped_enums.values():
        _process_enum_as_constants(cursor, output, options)
    # issue warnings for anonymus structs:
    for (type, cursor) in data.skipped_records.values():
        if type == _ElaboratedType.STRUCT:
            logging.warn("Skipped unamed struct decl", location=location)
        else:
            logging.warn("Skipped unamed union decl", location=location)

    return data.found_records
_process_file._visit_table = {
    clang.CursorKind.MACRO_DEFINITION    : _process_macro_def,
    clang.CursorKind.STRUCT_DECL         : _process_struct_decl,
    clang.CursorKind.ENUM_DECL           : _process_enum_decl,
    clang.CursorKind.FUNCTION_DECL       : _process_func_decl,
    clang.CursorKind.TYPEDEF_DECL        : _process_typedef_decl,
    clang.CursorKind.UNION_DECL          : _process_union_decl,
    clang.CursorKind.VAR_DECL            : _process_var_decl,
    clang.CursorKind.INCLUSION_DIRECTIVE : _no_op,
    clang.CursorKind.MACRO_INSTANTIATION : _no_op,
}

def process_file(filepath, options):
    process_files([filepath], options)

def process_files(files, options):
    """ Process the given files using the given options

    If a file in the list isn't found, nothing will be written to the output file.
    """

    # do a santity check on the output before doing all of that processing:
    if os.path.isdir(options.output):
        raise IsADirectoryError(errno.EISDIR, options.output)

    output = io.StringIO()
    actual_output = None
    found_records = set()

    if options.package:
        output.write(f'(cl:in-package #:{options.package})\n\n')

    try:
        for f in files:
            output.write(f";; next section imported from file {f}\n\n")
            found_records = _process_file(f, output, options, found_records)

        actual_output = ProcessOptions.output_file_from_option(options, 'w')

        output_text = output.getvalue().rstrip()
        actual_output.write(output_text)
        actual_output.write('\n')
    finally:
        output.close()
        if actual_output and not (actual_output == sys.stderr or actual_output == sys.stdout):
            actual_output.close()
