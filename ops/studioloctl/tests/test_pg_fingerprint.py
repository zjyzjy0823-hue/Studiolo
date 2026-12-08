"""Fingerprint command never changes archive/restore security or drops SQL."""
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "ops"))
from studioloctl.pg import Backup, _canonical_schema


class SchemaFingerprint(unittest.TestCase):
    Conn = {"PGHOST": "127.0.0.1", "PGPORT": "5432", "PGUSER": "fixture", "PGDATABASE": "fixture"}

    def dump(self, key, sql=b"ALTER TABLE demo OWNER TO owner;\n"):
        return (b"--\n-- PostgreSQL database dump\n--\n\n\\restrict " + key + b"\n\n"
                b"CREATE DATABASE fixture;\n\\unrestrict " + key + b"\n\\connect fixture\n\\restrict "
                + key + b"\n" + sql + b"\n--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict "
                + key + b"\n")

    def test_new_client_uses_stable_key_only_for_hashing(self):
        backup = Backup(Path("/example"), self.Conn, Path("/example"))
        backup._run = mock.Mock(side_effect=[b"  --restrict-key=KEY\n", self.dump(b"StudioloCtlFingerprint"),
                                              self.dump(b"StudioloCtlFingerprint")])
        self.assertEqual(backup.schema_fingerprint(), backup.schema_fingerprint())
        self.assertEqual(backup._run.call_count, 3)
        for call in backup._run.call_args_list[1:]:
            self.assertEqual(call.args[0], "pg_dump")
            for flag in ("--format=plain", "--schema-only", "--create", "--restrict-key=StudioloCtlFingerprint"):
                self.assertIn(flag, call.args[1])
            self.assertNotIn("output", call.kwargs)

    def test_unadvertised_option_is_not_sent_to_older_pg_dump(self):
        backup = Backup(Path("/example"), self.Conn, Path("/example"))
        raw = b"--\n-- PostgreSQL database dump\n--\nCREATE DATABASE fixture;\n"
        backup._run = mock.Mock(side_effect=[b"  --schema-only\n", raw])
        self.assertEqual(backup.schema_fingerprint(), _canonical_schema(raw))
        self.assertFalse(any(x.startswith("--restrict-key") for x in backup._run.call_args.args[1]))

    def test_owner_and_acl_contents_still_affect_fingerprint(self):
        key = b"StudioloCtlFingerprint"
        original = _canonical_schema(self.dump(key))
        self.assertNotEqual(original, _canonical_schema(self.dump(key, b"ALTER TABLE demo OWNER TO other;\n")))
        self.assertNotEqual(original, _canonical_schema(self.dump(
            key, b"ALTER TABLE demo OWNER TO owner;\nGRANT SELECT ON demo TO guest;\n")))
