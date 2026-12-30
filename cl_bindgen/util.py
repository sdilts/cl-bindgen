import argparse
import copy
import yaml
import errno
import subprocess
import shutil
import os.path
import re

import clang.cindex as clang

import cl_bindgen.processfile as processfile
import cl_bindgen.logging as logging
from cl_bindgen.inclusion_rules import process_inclusion_rules
import cl_bindgen.macro_util as macro_util
import cl_bindgen.mangler as mangler

def build_default_options():
    u_mangler =  mangler.UnderscoreMangler()
    k_mangler =   mangler.KeywordMangler()
    const_mangler = mangler.ConstantMangler()
    case_mangler = mangler.CamelCaseConverter()

    # manglers are applied in the order that they are given in these lists:
    # enum manglers transform enum fields, e.g. FOO, BAR in enum { FOO, BAR }
    enum_manglers = [case_mangler, k_mangler, u_mangler]
    # type mangers are applied to struct names, function names, and type names
    type_manglers = [case_mangler, u_mangler]
    # name manglers are applied to parameters and variables
    name_manglers = [case_mangler, u_mangler]
    # typedef manglers are applied to typedefs
    typedef_manglers = [case_mangler, u_mangler]
    constant_manglers = [u_mangler, const_mangler]

    return processfile.ProcessOptions(typedef_manglers=typedef_manglers,
                             enum_manglers=enum_manglers,
                             type_manglers=type_manglers,
                             name_manglers=name_manglers,
                             constant_manglers=constant_manglers,
                             macro_detector=macro_util.macro_matches_file_path)

class BatchException(Exception):

    def __init__(self, error_string):
        Exception.__init__(self, error_string)

def _process_pkg_config(pkg_names, arg_list):
    if executable := shutil.which('pkg-config'):
        result = subprocess.run([executable, '--cflags'] + pkg_names, capture_output=True)
        if not result.returncode == 0:
            raise BatchException(f"pkg-config command failed: {result.stderr}")
        include_dirs = result.stdout.strip().decode().split(' ')
        arg_list.extend(include_dirs)

    print(pkg_names, arg_list)

def _process_batch_options(option, dictionary):
    option = copy.copy(option)

    output = dictionary.get('output')
    args = dictionary.get('arguments')
    package = dictionary.get('package')
    force = dictionary.get('force')
    pkg_config = dictionary.get('pkg-config')
    ptr_handling = dictionary.get('pointer-expansion')
    enum_handling = dictionary.get('enum-constants')
    inline_handling = dictionary.get('make-inline')
    return_str = dictionary.get('string-return')
    if ptr_handling:
        option.expand_pointer_p = process_inclusion_rules(ptr_handling, list_arg='types')
    if inline_handling is not None:
        rules = []
        for r in inline_handling:
            rules.append(processfile.InlineRule(
                process_inclusion_rules(r),
                r.get('feature-flag')
            ))
        option.declaim_inline_rules.extend(rules)
    if enum_handling:
        option.enum_constant_p = process_inclusion_rules(enum_handling)
    if return_str:
        option.return_str_p = process_inclusion_rules(return_str)
    if output:
        option.output = output
    if args:
        option.arguments.extend(args)
    if package:
        option.package = package
    if force:
        if not isinstance(force, bool):
            raise BatchException(f"Invalid value in 'force' option: {force.__repr__()}")
        option.force = force
    if pkg_config:
        _process_pkg_config(pkg_config, option.arguments)

    return option


def _add_args_to_option(option, args):
    """ Return a new option object with the options specified by `args` and based on 'option' """
    option = copy.copy(option)
    if hasattr(args, 'output') and args.output:
        option.output = args.output
    if args.arguments:
        option.arguments.extend(args.arguments)
    if hasattr(args, 'package') and args.package:
        option.package = args.package
    if args.force:
        option.force = True
    return option

def _verify_document(document):
    return 'files' in document and 'output' in document

def process_batch_file(batchfile, options):
    """ Perform the actions specified in the batch file with the given base options

    If options are specified in the batch file that override the options given, those
    options will be used instead.
    """
    with open(batchfile, 'r') as f:
        data = yaml.load_all(f, Loader=yaml.Loader)
        for document in data:
            if not _verify_document(document):
                raise BatchException(f'Missing fields in batchfile "{batchfile}"')
            new_options = _process_batch_options(options, document)
            processfile.process_files(document['files'], new_options)

def _arg_batch_files(arguments, options):
    """ Perform the actions described in batch_files using `options` as the defaults """

    options = _add_args_to_option(options, arguments)
    try:
        for batch_file in arguments.inputs:
            process_batch_file(batch_file, options)
    except FileNotFoundError as err:
        logging.error(f'Batch file "{err.filename}" not found.\nNo output produced.')
        exit(err.errno)
    except IsADirectoryError as err:
        logging.error(f'"{err.filename}" is a directory.\nNo output produced.')
        exit(err.errno)
    except BatchException as err:
        logging.error(f'{str(err)}.', 'Exiting.')
        exit(errno.EINVAL)
    except processfile.ParserException as err:
        logging.error('Problem encountered while processing file:',
	              err.format_errors(),
	              'No output produced.',
	              sep='\n')
        exit(1)

def _arg_process_files(arguments, options):
    """ Process the files using the given parsed arguments and options """

    options = _add_args_to_option(options, arguments)
    try:
        processfile.process_files(arguments.inputs, options)
    except FileNotFoundError as err:
        logging.error(f'Input file "{err.strerror}" not found.\nNo output produced.')
        exit(err.errno)
    except IsADirectoryError as err:
        logging.error(f'"{err.strerror}" is a directory.\nNo output produced.')
        exit(err.errno)
    except processfile.ParserException as err:
        logging.error('Problem encountered while processing file:',
                      err.format_errors(),
                      'No output produced.',
                      sep='\n')
        exit(1)

def _build_parser():
    parser = argparse.ArgumentParser()

    parser.add_argument('--version',action='version',
                        version='CL-BINDGEN 1.7.0',
                        help="Print the version information")
    parser.add_argument('--libclang', metavar='FILE',
                        help='Load this libclang shared library (must match the Python bindings)')
    subparsers = parser.add_subparsers(required=True)

    batch_parser = subparsers.add_parser('batch', aliases=['b'],
                                         help="Process files using specification files",
                                         description="Instead of specifying options on the command line, .yaml files can be used to specify options and input files")
    batch_parser.add_argument('inputs', nargs='+',
                              metavar='batch files',
                              help="The batch files to process")
    batch_parser.add_argument('-a', metavar='compiler arguments',
                                dest='arguments',
                                nargs=argparse.REMAINDER,
                                help='Consume the rest of the arguments and pass them to libclang')
    batch_parser.add_argument('-f',
                              action='store_true',
                              dest='force',
                              help='ignore parsing errors')
    batch_parser.set_defaults(func=_arg_batch_files)


    process_parser = subparsers.add_parser('files',aliases=['f'],
                                           help="Specify options and files on the command line")
    process_parser.add_argument('inputs',nargs='+',
                                metavar="input files",
                                help="The input files to cl-bindgen")
    process_parser.add_argument('-o',
                                metavar='output',
                                dest='output',
                                help="Specify where to place the generated output.")
    process_parser.add_argument('-p',
                                metavar='package',
                                dest='package',
                                help="Output an in-package form with the given package at the top of the output")
    process_parser.add_argument('-a', metavar='compiler arguments',
                                dest='arguments',
                                nargs=argparse.REMAINDER,
                                help='Consume the rest of the arguments and pass them to libclang')
    process_parser.add_argument('-f',
                                action='store_true',
                                dest='force',
                                help='ignore parsing errors')
    process_parser.set_defaults(func=_arg_process_files)

    return parser

def _guess_clang_version():
    filename = os.path.basename(clang.conf.get_filename())
    found = re.match(r'libclang-([0-9]+)(?:\.[0-9]+)*\.so(?:\.|$)', filename)
    if found:
        return found.group(1)
    else:
        return None

def find_clang_resource_dir():
    if version := _guess_clang_version():
        exec_name = 'clang-' + version
    else:
        exec_name = 'clang'
        logging.warn("could not determine clang version. System header files",
                     "may not be processed correctly.")

    if executable := shutil.which(exec_name):
        result = subprocess.run([executable, '--print-resource-dir'], capture_output=True)
        path = result.stdout.strip().decode()
        inc_path = os.path.join(path, "include")
        # probably don't need the sanity check, but it might prevent some problems
        if os.path.exists(inc_path):
            return inc_path
    return None

def add_clang_dir(parsed_args):
    if clang_inc_dir := find_clang_resource_dir():
        clang_args = parsed_args.arguments
        if not clang_args:
            clang_args = []
            parsed_args.arguments = clang_args
        clang_args.append('-I' + clang_inc_dir)
    else:
        logging.warn('Could not find clang include directory. It must be manually added as a clang argument')

def dispatch_from_arguments(arguments, options):
    """ Use the given arguments and manglers to perform the main task of cl-bindgen """

    parser = _build_parser()

    if not len(arguments) > 0:
        parser.print_help()
        exit(1)

    args = parser.parse_args(arguments)

    if args.libclang:
        if clang.Config.loaded:
            parser.error('--libclang must be specified before loading libclang')
        clang.Config.set_library_file(args.libclang)

    add_clang_dir(args)

    try:
        return args.func(args, options)
    except clang.LibclangError as err:
        parser.error(f'{err}\nUse --libclang FILE to select a library matching the Python bindings.')
