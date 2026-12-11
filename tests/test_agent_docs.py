import inspect
import re
import subprocess
import unittest
from pathlib import Path

from japanese_frequency import (
    analyze_media,
    classify_jpdb_rank,
    export_media_analysis_csv,
    export_priority_words_csv,
    export_priority_words_txt,
    get_known_spelling,
    get_media_source,
    get_word_profile,
    import_media_vocabulary,
    import_migaku_known_words,
    lookup_frequency,
    mark_known,
    prioritize_unknown_word_file,
    record_encounter,
    recommend_media_word,
    set_in_anki,
)
from japanese_frequency.tools import (
    analyze_japanese_media,
    get_japanese_word_profile,
    import_japanese_media_vocabulary,
    import_migaku_known_vocabulary,
    lookup_japanese_frequency,
    mark_japanese_word_known,
    prioritize_japanese_word_file,
    recommend_japanese_media_word,
    record_japanese_encounter,
    set_japanese_word_anki_status,
)


def _section(text, heading):
    start = text.index(heading) + len(heading)
    end = text.find("\n## ", start)
    return text[start:] if end == -1 else text[start:end]


class AgentDocumentationTests(unittest.TestCase):
    def test_agent_guide_documents_exact_exported_api_and_wrapper_signatures(self):
        text = Path("AGENTS.md").read_text(encoding="utf-8")
        section = _section(text, "## Public Interfaces")
        functions = (
            get_known_spelling,
            get_media_source,
            import_migaku_known_words,
            import_media_vocabulary,
            analyze_media,
            export_media_analysis_csv,
            recommend_media_word,
            import_migaku_known_vocabulary,
            import_japanese_media_vocabulary,
            analyze_japanese_media,
            recommend_japanese_media_word,
            lookup_frequency,
            classify_jpdb_rank,
            get_word_profile,
            record_encounter,
            mark_known,
            set_in_anki,
            prioritize_unknown_word_file,
            export_priority_words_txt,
            export_priority_words_csv,
            prioritize_japanese_word_file,
            lookup_japanese_frequency,
            get_japanese_word_profile,
            record_japanese_encounter,
            mark_japanese_word_known,
            set_japanese_word_anki_status,
        )
        expected = {
            f"`{function.__name__}{inspect.signature(function)}`"
            for function in functions
        }
        declarations = re.findall(
            r"`[A-Za-z_]\w*\([^`\n]*\)(?: -> [^`\n]+)?`", section
        )
        self.assertEqual(set(declarations), expected)
        self.assertEqual(len(declarations), len(expected))

        names = "|".join(re.escape(function.__name__) for function in functions)
        outside = text.replace(section, "", 1)
        outside_declarations = re.findall(
            rf"`(?:{names})\([^`\n]*\)(?: -> [^`\n]+)?`",
            outside,
        )
        self.assertEqual(outside_declarations, [])

    def test_agent_guide_documents_complete_cli_syntax(self):
        text = Path("AGENTS.md").read_text(encoding="utf-8")
        section = _section(text, "## CLI Contract")
        commands = (
            "python -m japanese_frequency [--db DB_PATH] lookup WORD [READING]",
            "python -m japanese_frequency [--db DB_PATH] profile WORD [READING]",
            "python -m japanese_frequency [--db DB_PATH] encounter WORD [READING]",
            "python -m japanese_frequency [--db DB_PATH] known WORD [READING] [--value {true,false}]",
            "python -m japanese_frequency [--db DB_PATH] anki WORD [READING] [--value {true,false}]",
            "python -m japanese_frequency [--db DB_PATH] import-known PATH",
            "python -m japanese_frequency [--db DB_PATH] import-media PATH --source-key SOURCE_KEY [--name DISPLAY_NAME]",
            "python -m japanese_frequency [--db DB_PATH] analyze-media SOURCE_KEY [--limit LIMIT] [--output PATH]",
            "python -m japanese_frequency [--db DB_PATH] recommend-media SOURCE_KEY WORD [READING] [--failed-recall {true,false}] [--successful-inference {true,false}] [--transparent-composition {true,false}] [--personally-useful {true,false}]",
            "python -m japanese_frequency [--db DB_PATH] mine-file PATH [--output PATH] [--report PATH] [--limit LIMIT] [--overwrite]",
        )
        for command in commands:
            with self.subTest(command=command):
                self.assertIn(command, section)

    def test_agent_guide_documents_complete_tool_and_cli_envelopes(self):
        text = Path("AGENTS.md").read_text(encoding="utf-8")
        section = _section(text, "## Envelope Contract")
        schemas = (
            '{"ok": true, "result": <object>}',
            '{"ok": false, "error": {"type": "<code>", "message": "<safe message>"}}',
            '{"ok": false, "error": {"type": "ambiguous_reading", "message": "<safe message>", "matches": ["<reading>"]}}',
            '{"error": {"type": "<code>", "message": "<safe message>"}}',
            '{"error": {"type": "ambiguous_reading", "message": "<safe message>", "matches": ["<reading>"]}}',
        )
        for schema in schemas:
            with self.subTest(schema=schema):
                self.assertIn(schema, section)

    def test_agent_guide_makes_setup_network_and_mutation_safety_explicit(self):
        text = " ".join(
            _section(
                Path("AGENTS.md").read_text(encoding="utf-8"), "## Readiness"
            )
            .lower()
            .split()
        )
        required = (
            "running python setup_database.py without --jpdb-source downloads",
            "prefer offline setup with already-downloaded local sources",
            "--jpdb-source",
            "--with-bccwj",
            "--bccwj-source",
            "pinned sha-256",
            "explicit user authorization before any download or database mutation",
        )
        for fragment in required:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, text)

    def test_agent_guide_states_privacy_and_mutation_rules(self):
        text = " ".join(
            Path("AGENTS.md").read_text(encoding="utf-8").lower().split()
        )
        required = {
            "never upload personal files or data",
            "never dump the full database into model context",
            "never use frequency as the sole decision",
            "use report files for large output",
            "explicit user instruction or explicit evidence",
        }
        self.assertEqual(
            required - set(filter(lambda item: item in text, required)), set()
        )

    def test_readme_links_agent_guide(self):
        self.assertIn(
            "[AGENTS.md](AGENTS.md)", Path("README.md").read_text(encoding="utf-8")
        )

    def test_ignore_rules_scope_personal_import_patterns(self):
        lines = Path(".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("data/imports/", lines)
        self.assertNotIn("*.txt", lines)
        self.assertNotIn("*.csv", lines)
        for path in (
            "data/imports/private/export.bin",
            "data/imports/media/deep/episode.csv",
        ):
            with self.subTest(path=path):
                result = subprocess.run(
                    ["git", "check-ignore", "--no-index", path],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
