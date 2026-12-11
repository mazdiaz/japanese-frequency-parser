import csv
import socket
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from japanese_frequency.database import get_connection, initialize_database
from japanese_frequency.errors import (
    FrequencySourceMissingError,
    InvalidInputError,
    MigakuSnapshotMissingError,
    SourceFormatError,
)
from japanese_frequency.knowledge import import_migaku_known_words
from japanese_frequency.priority import (
    export_priority_words_csv,
    export_priority_words_txt,
    prioritize_unknown_word_file,
)


class PriorityTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.db_path = self.root / "frequency.db"
        self.words_path = self.root / "words_to_mine.txt"
        initialize_database(self.db_path)
        self.seed_source_metadata("jpdb")

    def tearDown(self):
        self.temporary_directory.cleanup()

    def write_words(self, text):
        self.words_path.write_text(text, encoding="utf-8")
        return self.words_path

    def execute(self, sql, parameters=()):
        with closing(get_connection(self.db_path)) as connection:
            connection.execute(sql, parameters)
            connection.commit()

    def seed_source_metadata(self, source):
        self.execute(
            """
            INSERT INTO source_metadata(
                source, version, filename, imported_at, source_row_count,
                entry_count, sha256, notes
            ) VALUES (?, 'test', ?, '2026-08-25T00:00:00Z', 1, 1, ?, 'test')
            """,
            (source, f"{source}.tsv", "0" * 64),
        )

    def seed_frequency(self, word, reading, source, rank):
        self.execute(
            "INSERT INTO frequency(word, reading, source, rank) VALUES (?, ?, ?, ?)",
            (word, reading, source, rank),
        )

    def import_known(self, text):
        path = self.root / "known.txt"
        path.write_text(text, encoding="utf-8")
        return import_migaku_known_words(path, db_path=self.db_path)

    def test_input_normalizes_deduplicates_and_tracks_counts_without_scoring_duplicates(self):
        self.seed_frequency("面影", "おもかげ", "jpdb", 10)
        self.seed_frequency("がく", "がく", "jpdb", 20)
        self.import_known("既知\n")

        analysis = prioritize_unknown_word_file(
            self.write_words(" 面影 \n\nか\u3099く\nがく\n面影\n"),
            db_path=self.db_path,
        )

        self.assertEqual(analysis["summary"]["source_rows"], 4)
        self.assertEqual(analysis["summary"]["unique_words"], 2)
        self.assertEqual(
            {candidate["word"] for candidate in analysis["candidates"]},
            {"面影", "がく"},
        )
        self.assertEqual(
            {candidate["word"]: candidate["input_count"] for candidate in analysis["candidates"]},
            {"面影": 2, "がく": 2},
        )

        self.write_words(" 面影 \nか\u3099く\nがく\n")
        without_duplicate = prioritize_unknown_word_file(
            self.words_path, db_path=self.db_path
        )
        self.assertEqual(
            [candidate["word"] for candidate in analysis["candidates"]],
            [candidate["word"] for candidate in without_duplicate["candidates"]],
        )
        self.assertEqual(
            [candidate["priority_score"] for candidate in analysis["candidates"]],
            [candidate["priority_score"] for candidate in without_duplicate["candidates"]],
        )

    def test_migaku_filter_is_exact_spelling_level_and_ignores_personal_state(self):
        for word, reading, rank in (
            ("既知", "きち", 1),
            ("個人既知", "こじんきち", 2),
            ("カード済み", "カードずみ", 3),
        ):
            self.seed_frequency(word, reading, "jpdb", rank)
        self.import_known("既知\n")
        self.execute(
            "INSERT INTO user_words(word, reading, known, in_anki) VALUES (?, ?, 1, 1)",
            ("個人既知", "こじんきち"),
        )
        self.execute(
            "INSERT INTO user_words(word, reading, known, in_anki) VALUES (?, ?, 0, 1)",
            ("カード済み", "カードずみ"),
        )

        analysis = prioritize_unknown_word_file(
            self.write_words("既知\n個人既知\nカード済み\n"),
            db_path=self.db_path,
        )

        self.assertEqual(analysis["summary"]["migaku_known_filtered"], 1)
        self.assertEqual(analysis["summary"]["unknown_candidates"], 2)
        self.assertEqual(
            [candidate["word"] for candidate in analysis["candidates"]],
            ["個人既知", "カード済み"],
        )

    def test_missing_migaku_snapshot_fails_with_import_instruction(self):
        self.seed_frequency("読む", "よむ", "jpdb", 1)

        with self.assertRaises(MigakuSnapshotMissingError) as error:
            prioritize_unknown_word_file(
                self.write_words("読む\n"), db_path=self.db_path
            )

        self.assertEqual(error.exception.code, "migaku_snapshot_missing")
        self.assertIn("import-known", str(error.exception))

    def test_best_rank_is_selected_across_all_readings_for_each_source(self):
        self.seed_source_metadata("bccwj_luw")
        self.seed_frequency("開く", "ひらく", "jpdb", 100)
        self.seed_frequency("開く", "あく", "jpdb", 5)
        self.seed_frequency("開く", "ひらく", "bccwj_luw", 20)
        self.seed_frequency("開く", "あく", "bccwj_luw", 3)
        self.import_known("別語\n")

        analysis = prioritize_unknown_word_file(
            self.write_words("開く\n"), db_path=self.db_path
        )

        candidate = analysis["candidates"][0]
        self.assertEqual(candidate["word"], "開く")
        self.assertEqual(candidate["jpdb_rank"], 5)
        self.assertEqual(candidate["bccwj_rank"], 3)
        self.assertEqual(len(analysis["candidates"]), 1)

    def test_default_weights_use_jpdb_primary_and_bccwj_secondary(self):
        self.seed_source_metadata("bccwj_luw")
        self.seed_frequency("JPDB優位", "じぇい", "jpdb", 1)
        self.seed_frequency("JPDB優位", "じぇい", "bccwj_luw", 100)
        self.seed_frequency("BCCWJ優位", "びい", "jpdb", 100)
        self.seed_frequency("BCCWJ優位", "びい", "bccwj_luw", 1)
        self.import_known("別語\n")

        analysis = prioritize_unknown_word_file(
            self.write_words("BCCWJ優位\nJPDB優位\n"), db_path=self.db_path
        )

        self.assertEqual(
            [candidate["word"] for candidate in analysis["candidates"]],
            ["JPDB優位", "BCCWJ優位"],
        )
        self.assertEqual(analysis["candidates"][0]["priority_score"], 70.0)
        self.assertEqual(analysis["candidates"][1]["priority_score"], 30.0)
        self.assertTrue(analysis["summary"]["jpdb_available"])
        self.assertTrue(analysis["summary"]["bccwj_available"])

    def test_bccwj_absence_renormalizes_to_jpdb_only(self):
        self.seed_frequency("高", "こう", "jpdb", 1)
        self.seed_frequency("低", "てい", "jpdb", 100)
        self.import_known("別語\n")

        analysis = prioritize_unknown_word_file(
            self.write_words("低\n高\n"), db_path=self.db_path
        )

        self.assertFalse(analysis["summary"]["bccwj_available"])
        self.assertEqual(analysis["candidates"][0]["word"], "高")
        self.assertEqual(analysis["candidates"][0]["priority_score"], 100.0)
        self.assertEqual(analysis["candidates"][1]["priority_score"], 0.0)

    def test_missing_jpdb_source_fails_even_when_migaku_exists(self):
        self.import_known("読む\n")
        self.execute("DELETE FROM source_metadata WHERE source='jpdb'")

        with self.assertRaises(FrequencySourceMissingError) as error:
            prioritize_unknown_word_file(
                self.write_words("未知\n"), db_path=self.db_path
            )

        self.assertEqual(error.exception.code, "frequency_source_missing")
        self.assertIn("jpdb", str(error.exception))

    def test_words_absent_from_both_corpora_are_kept_at_bottom(self):
        self.seed_frequency("普通", "ふつう", "jpdb", 1)
        self.seed_frequency("普通", "ふつう", "bccwj_luw", 1)
        self.seed_source_metadata("bccwj_luw")
        self.import_known("別語\n")

        analysis = prioritize_unknown_word_file(
            self.write_words("未知語\n普通\n"), db_path=self.db_path
        )

        self.assertEqual(
            [candidate["word"] for candidate in analysis["candidates"]],
            ["普通", "未知語"],
        )
        self.assertEqual(analysis["summary"]["corpus_absent"], 1)
        self.assertTrue(analysis["candidates"][1]["corpus_absent"])
        self.assertEqual(analysis["candidates"][1]["priority_score"], 0.0)

    def test_deterministic_ties_prefer_populated_ranks_then_word(self):
        self.seed_frequency("Z有JPDB", "ぜっと", "jpdb", 100)
        self.seed_frequency("Z有JPDB", "ぜっと", "bccwj_luw", 100)
        self.seed_frequency("A有JPDB", "えい", "jpdb", 100)
        self.seed_source_metadata("bccwj_luw")
        self.import_known("別語\n")

        analysis = prioritize_unknown_word_file(
            self.write_words("未知B\nA有JPDB\n未知A\nZ有JPDB\n"),
            db_path=self.db_path,
        )

        self.assertEqual(
            [candidate["word"] for candidate in analysis["candidates"]],
            ["Z有JPDB", "A有JPDB", "未知A", "未知B"],
        )

    def test_limit_is_applied_after_global_ranking_and_validates_values(self):
        for index, word in enumerate(("一", "二", "三"), start=1):
            self.seed_frequency(word, word, "jpdb", index)
        self.import_known("別語\n")
        self.write_words("三\n一\n二\n")

        all_words = prioritize_unknown_word_file(
            self.words_path, db_path=self.db_path
        )
        none = prioritize_unknown_word_file(
            self.words_path, limit=0, db_path=self.db_path
        )
        top_two = prioritize_unknown_word_file(
            self.words_path, limit=2, db_path=self.db_path
        )

        self.assertEqual(all_words["summary"]["returned_candidates"], 3)
        self.assertEqual(none["summary"]["returned_candidates"], 0)
        self.assertEqual(
            [candidate["word"] for candidate in top_two["candidates"]],
            ["一", "二"],
        )
        for invalid in (-1, True, 1.5, "1"):
            with self.subTest(limit=invalid):
                with self.assertRaises(InvalidInputError):
                    prioritize_unknown_word_file(
                        self.words_path, limit=invalid, db_path=self.db_path
                    )

    def test_analysis_is_read_only_and_does_not_use_network(self):
        self.seed_frequency("読む", "よむ", "jpdb", 1)
        self.import_known("別語\n")
        self.write_words("読む\n未知\n")
        before = self.database_state()

        class OfflineSocket(socket.socket):
            def connect(self, *args, **kwargs):
                raise AssertionError("socket.connect used")

            def connect_ex(self, *args, **kwargs):
                raise AssertionError("socket.connect_ex used")

        with patch(
            "socket.create_connection", side_effect=AssertionError("network used")
        ), patch("socket.socket", OfflineSocket):
            prioritize_unknown_word_file(self.words_path, db_path=self.db_path)

        self.assertEqual(self.database_state(), before)

    def database_state(self):
        with closing(get_connection(self.db_path)) as connection:
            return tuple(
                tuple(tuple(row) for row in connection.execute(query))
                for query in (
                    "SELECT * FROM frequency ORDER BY source, word, reading",
                    "SELECT * FROM source_metadata ORDER BY source",
                    "SELECT * FROM known_spellings ORDER BY source, word",
                    "SELECT * FROM personal_source_metadata ORDER BY source",
                    "SELECT * FROM user_words ORDER BY word, reading",
                )
            )

    def test_txt_export_is_minimal_utf8_and_supports_explicit_overwrite(self):
        self.seed_frequency("高", "こう", "jpdb", 1)
        self.seed_frequency("低", "てい", "jpdb", 100)
        self.import_known("別語\n")
        analysis = prioritize_unknown_word_file(
            self.write_words("低\n高\n"), db_path=self.db_path
        )
        output = self.root / "priority.txt"

        result = export_priority_words_txt(analysis, output)

        self.assertEqual(result, {"output_path": str(output), "word_count": 2})
        self.assertEqual(output.read_text(encoding="utf-8"), "高\n低\n")
        with self.assertRaises(SourceFormatError):
            export_priority_words_txt(analysis, output)
        export_priority_words_txt(analysis, output, overwrite=True)
        self.assertEqual(output.read_text(encoding="utf-8"), "高\n低\n")

    def test_txt_export_cleans_part_after_atomic_failure(self):
        self.seed_frequency("読む", "よむ", "jpdb", 1)
        self.import_known("別語\n")
        analysis = prioritize_unknown_word_file(
            self.write_words("読む\n"), db_path=self.db_path
        )
        output = self.root / "atomic.txt"

        with patch(
            "japanese_frequency.priority.os.link", side_effect=OSError("denied")
        ):
            with self.assertRaises(SourceFormatError):
                export_priority_words_txt(analysis, output)

        self.assertFalse(output.exists())
        self.assertEqual(list(self.root.glob("atomic.txt.*.part")), [])

    def test_csv_export_contains_diagnostic_columns_in_priority_order(self):
        self.seed_frequency("読む", "よむ", "jpdb", 1)
        self.seed_frequency("未知", "みち", "jpdb", 100)
        self.import_known("別語\n")
        analysis = prioritize_unknown_word_file(
            self.write_words("未知\n読む\n"), db_path=self.db_path
        )
        report = self.root / "report.csv"

        result = export_priority_words_csv(analysis, report)

        self.assertEqual(result, {"output_path": str(report), "row_count": 2})
        with report.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.DictReader(source))
        self.assertEqual(
            list(rows[0]),
            [
                "priority",
                "word",
                "priority_score",
                "input_count",
                "jpdb_rank",
                "bccwj_rank",
                "jpdb_commonness",
                "bccwj_commonness",
                "corpus_absent",
            ],
        )
        self.assertEqual([row["word"] for row in rows], ["読む", "未知"])
        self.assertEqual([row["priority"] for row in rows], ["1", "2"])


if __name__ == "__main__":
    unittest.main()
