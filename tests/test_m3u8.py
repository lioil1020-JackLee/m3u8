import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import m3u8
import tool_updater


class EpisodeSelectionTests(unittest.TestCase):
    def test_valid_mixed_selection(self):
        self.assertEqual(
            m3u8.parse_episode_selection('1-3,8,10-12', 12),
            {1, 2, 3, 8, 10, 11, 12},
        )

    def test_out_of_range_range_is_rejected(self):
        with self.assertRaises(ValueError):
            m3u8.parse_episode_selection('999-1000', 10)

    def test_invalid_text_is_rejected(self):
        with self.assertRaises(ValueError):
            m3u8.parse_episode_selection('abc', 10)


class M3u8UrlTests(unittest.TestCase):
    def test_signed_queries_remain_distinct(self):
        first = 'https://cdn.example/video.m3u8?token=first'
        second = 'https://cdn.example/video.m3u8?token=second'
        self.assertNotEqual(
            m3u8.normalize_m3u8_url(first),
            m3u8.normalize_m3u8_url(second),
        )


class FormattingTests(unittest.TestCase):
    def test_show_name_removes_movieffm_promotional_suffix(self):
        self.assertEqual(
            m3u8.normalize_show_name('斗羅大陸2：絕世唐門全集線上看movieffm'),
            '斗羅大陸2：絕世唐門',
        )

    def test_show_name_handles_site_suffix_after_title_separator(self):
        self.assertEqual(
            m3u8.normalize_show_name('斗羅大陸2：絕世唐門 - 全集線上看movieffm'),
            '斗羅大陸2：絕世唐門',
        )

    def test_duplicate_episode_numbers_are_deduplicated_for_retry_input(self):
        self.assertEqual(m3u8.format_episode_ranges([153, 153, 154]), '153-154')

    def test_duplicate_episode_suffix_produces_unique_status_identity(self):
        first = m3u8.build_episode_identity('Show', 1, 153, '')
        second = m3u8.build_episode_identity('Show', 1, 153, '-2')
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first[1], 'E153')
        self.assertEqual(second[1], 'E153-2')


class TempSessionTests(unittest.TestCase):
    def test_default_tmp_root_uses_system_temp_without_explicit_path(self):
        args = SimpleNamespace(tmp_root=None, ram_tmp=False)
        tmp_root, mode = m3u8.resolve_tmp_root(tempfile.gettempdir(), args)
        self.assertEqual(mode, 'os-temp')
        self.assertTrue(tmp_root.startswith(tempfile.gettempdir()))

    def test_cleanup_only_removes_current_session(self):
        with tempfile.TemporaryDirectory() as root:
            sibling = os.path.join(root, 'keep.txt')
            with open(sibling, 'w', encoding='utf-8') as handle:
                handle.write('keep')

            session = m3u8.create_tmp_session(root)
            work_file = os.path.join(session, 'download.part')
            with open(work_file, 'w', encoding='utf-8') as handle:
                handle.write('temporary')

            self.assertTrue(m3u8.cleanup_tmp_session(session))
            self.assertFalse(os.path.exists(session))
            self.assertTrue(os.path.isfile(sibling))

    def test_cleanup_refuses_non_session_directory(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                m3u8.cleanup_tmp_session(root)


class ToolProcessTests(unittest.TestCase):
    def test_hidden_subprocess_kwargs_hide_windows_console(self):
        with mock.patch.object(m3u8.os, 'name', 'nt'):
            kwargs = m3u8.hidden_subprocess_kwargs()
        self.assertEqual(kwargs['creationflags'], m3u8.subprocess.CREATE_NO_WINDOW)
        self.assertTrue(kwargs['startupinfo'].dwFlags & m3u8.subprocess.STARTF_USESHOWWINDOW)
        self.assertEqual(kwargs['startupinfo'].wShowWindow, m3u8.subprocess.SW_HIDE)

    def test_hidden_subprocess_kwargs_are_empty_off_windows(self):
        with mock.patch.object(m3u8.os, 'name', 'posix'):
            self.assertEqual(m3u8.hidden_subprocess_kwargs(), {})

    def test_queue_writer_emits_complete_lines_and_flushes_tail(self):
        lines = []
        writer = m3u8.QueueTextWriter(lines.append)
        writer.write('第一行\n第二')
        writer.write('行')
        writer.flush()
        self.assertEqual(lines, ['第一行', '第二行'])

    def test_run_downloader_adds_all_tool_directories_to_path(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = os.path.abspath(root)
            downloader_dir = os.path.join(root_path, 'downloader')
            ffmpeg_dir = os.path.join(root_path, 'bundled')
            os.makedirs(downloader_dir)
            os.makedirs(ffmpeg_dir)
            downloader = os.path.join(downloader_dir, 'N_m3u8DL-RE.exe')
            ffmpeg = os.path.join(ffmpeg_dir, 'ffmpeg.exe')
            ffprobe = os.path.join(ffmpeg_dir, 'ffprobe.exe')
            for path in (downloader, ffmpeg, ffprobe):
                open(path, 'wb').close()

            completed = SimpleNamespace(returncode=0, stdout='')
            with mock.patch.object(
                m3u8,
                'resolve_tool_path',
                side_effect=lambda name: {
                    'N_m3u8DL-RE.exe': downloader,
                    'ffmpeg.exe': ffmpeg,
                    'ffprobe.exe': ffprobe,
                }[name],
            ), mock.patch.object(m3u8.subprocess, 'run', return_value=completed) as run:
                tmp_dir = m3u8.run_downloader(
                    'https://example.invalid/video.m3u8',
                    os.path.join(root_path, 'out'),
                    'Show.S001.E001',
                    os.path.join(root_path, 'tmp'),
                )

            self.assertTrue(os.path.isdir(tmp_dir))
            env_path = run.call_args.kwargs['env']['PATH'].split(os.pathsep)
            self.assertIn(downloader_dir, env_path)
            self.assertIn(ffmpeg_dir, env_path)
            kwargs = run.call_args.kwargs
            self.assertEqual(kwargs['creationflags'], m3u8.subprocess.CREATE_NO_WINDOW)

    def test_tool_updater_version_probe_hides_windows_console(self):
        with tempfile.TemporaryDirectory() as root:
            executable = m3u8.os.path.join(root, 'tool.exe')
            open(executable, 'wb').close()
            completed = SimpleNamespace(returncode=0, stdout='tool 1.2.3\n')
            with mock.patch.object(tool_updater.os, 'name', 'nt'), \
                 mock.patch.object(tool_updater.subprocess, 'run', return_value=completed) as run:
                tool_updater._run_version(tool_updater.Path(executable), ['--version'])
            kwargs = run.call_args.kwargs
            self.assertEqual(kwargs['creationflags'], tool_updater.subprocess.CREATE_NO_WINDOW)

    def test_update_cli_reports_failed_exit_code(self):
        args = SimpleNamespace(check_tools_update=False, update_tools=True)
        failed = tool_updater.ToolUpdateResult('FFmpeg/ffprobe', 'failed', message='network error')
        with mock.patch.object(m3u8, 'parse_args', return_value=args), \
             mock.patch.object(m3u8, 'update_all_tools', return_value=[failed]), \
             mock.patch.object(m3u8, 'safe_print'):
            result = m3u8.main()
        self.assertTrue(result['aborted'])
        self.assertEqual(result['exit_code'], 1)

    def test_merge_failure_reports_ffmpeg_output(self):
        with tempfile.TemporaryDirectory() as root:
            raw_playlist = os.path.join(root, 'raw.m3u8')
            ffmpeg = os.path.join(root, 'ffmpeg.exe')
            with open(raw_playlist, 'w', encoding='utf-8') as handle:
                handle.write('#EXTM3U\n')
            with open(ffmpeg, 'wb'):
                pass
            failed = SimpleNamespace(returncode=1, stdout='invalid input playlist')
            with mock.patch.object(m3u8.subprocess, 'run', return_value=failed), \
                 mock.patch.object(m3u8, 'safe_print') as safe_print:
                self.assertFalse(
                    m3u8.merge_ts_to_mp4(
                        root,
                        os.path.join(root, 'out.mp4'),
                        ffmpeg_path=ffmpeg,
                        clean=False,
                    )
                )
            self.assertTrue(
                any('invalid input playlist' in str(call.args[0]) for call in safe_print.call_args_list)
            )


if __name__ == '__main__':
    unittest.main()
