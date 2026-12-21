import os
import tempfile
import unittest

import m3u8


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
    def test_duplicate_episode_numbers_are_deduplicated_for_retry_input(self):
        self.assertEqual(m3u8.format_episode_ranges([153, 153, 154]), '153-154')

    def test_duplicate_episode_suffix_produces_unique_status_identity(self):
        first = m3u8.build_episode_identity('Show', 1, 153, '')
        second = m3u8.build_episode_identity('Show', 1, 153, '-2')
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first[1], 'E153')
        self.assertEqual(second[1], 'E153-2')


class TempSessionTests(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()
