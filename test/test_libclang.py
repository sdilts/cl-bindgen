import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from cl_bindgen import util


class LibclangTest(unittest.TestCase):
    def test_default_library_is_preserved(self):
        with patch.object(util.clang.Config, 'set_library_file') as set_library, \
                patch.object(util, 'add_clang_dir'), patch.object(util, '_arg_process_files'):
            util.dispatch_from_arguments(['files', 'input.h'], util.build_default_options())
            set_library.assert_not_called()

    def test_select_library_before_finding_headers(self):
        library = '/opt/libclang-21/lib/libclang-19.so.1'
        for command, handler in [('f', '_arg_process_files'), ('b', '_arg_batch_files')]:
            with self.subTest(command=command), \
                    patch.object(util.clang.Config, 'loaded', False), \
                    patch.object(util.clang.Config, 'library_file', None), \
                    patch.object(util.shutil, 'which', return_value=None) as which, \
                    patch.object(util, handler) as run, redirect_stderr(io.StringIO()):
                util.dispatch_from_arguments(['--libclang', library, command, 'input'],
                                             util.build_default_options())
                self.assertEqual(util.clang.conf.get_filename(), library)
                which.assert_called_once_with('clang-19')
                run.assert_called_once()

    def test_library_error_explains_how_to_select_a_matching_library(self):
        error = util.clang.LibclangError('libclang-19.so not found')
        with patch.object(util, 'add_clang_dir'), \
                patch.object(util.processfile, 'process_files', side_effect=error), \
                redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            util.dispatch_from_arguments(['f', 'input.h'], util.build_default_options())
        self.assertIn('libclang-19.so not found', stderr.getvalue())
        self.assertIn('--libclang', stderr.getvalue())
