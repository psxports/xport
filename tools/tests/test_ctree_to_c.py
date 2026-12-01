import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from ctree_to_c import run
from ctree_z3_verify import verify
from ida_ctree_schema import validate


FIXTURES=Path(__file__).parent/"fixtures"/"ctree_to_c"


class CTreeToCTests(unittest.TestCase):
    def translate(self,game,split):
        with tempfile.TemporaryDirectory() as directory:
            report=run(FIXTURES/f"{game}-{split}.ctree.json",FIXTURES/f"{game}-{split}.manifest.json",Path(directory)/"generated")
            code=Path(report["candidate"]).read_text(encoding="utf-8") if report["candidate"] else ""
            return report,code

    def test_frozen_development_and_holdout_corpora(self):
        for game in ("rapidracer","roadrashjailbreak"):
            for split in ("development","holdout"):
                with self.subTest(game=game,split=split):
                    report,code=self.translate(game,split)
                    self.assertEqual(report["status"],"candidate")
                    self.assertIn("xport_trace.h",code)
                    self.assertIn('#include "xport.h"',code)
                    self.assertNotRegex(code, r'\b(?:u?int\d+|uintptr|intptr|size)_t\b')
                    self.assertNotIn("switch (",code)
                    self.assertNotIn("registers[",code)

    def test_guest_load_store_and_signed_compare_are_explicit(self):
        _,rr=self.translate("rapidracer","development")
        _,rrj=self.translate("roadrashjailbreak","development")
        _,holdout=self.translate("roadrashjailbreak","holdout")
        self.assertIn("r_u32",rr)
        self.assertIn("w_u32",rr)
        self.assertIn("r_s16",rrj)
        self.assertIn("(sint32)",holdout)

    def test_changed_ctree_identity_is_rejected(self):
        manifest=json.loads((FIXTURES/"rapidracer-development.manifest.json").read_text())
        manifest["ctree"]["sha256"]="0"*64
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"manifest.json";path.write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError,"identity"):
                run(FIXTURES/"rapidracer-development.ctree.json",path,Path(directory)/"generated")

    def test_intrinsic_is_a_concrete_gap(self):
        document=json.loads((FIXTURES/"rapidracer-development.ctree.json").read_text())
        call=next(n for n in document["nodes"] if n["op_name"]=="call")
        call["op_name"]="helper"
        with tempfile.TemporaryDirectory() as directory:
            ctree=Path(directory)/"tree.json";ctree.write_text(json.dumps(document))
            manifest=json.loads((FIXTURES/"rapidracer-development.manifest.json").read_text())
            manifest["ctree"]["sha256"]=hashlib.sha256(ctree.read_bytes()).hexdigest()
            mp=Path(directory)/"manifest.json";mp.write_text(json.dumps(manifest))
            report=run(ctree,mp,Path(directory)/"generated")
            self.assertEqual(report["status"],"unsupported")
            self.assertEqual(report["gaps"][0]["code"],"unsupported-intrinsic")

    def test_hand_edited_source_directory_is_never_a_target(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError,"hand-edited"):
                run(FIXTURES/"rapidracer-development.ctree.json",FIXTURES/"rapidracer-development.manifest.json",Path(directory)/"src"/"generated")

    def test_missing_optional_solver_never_becomes_pass(self):
        document=validate(json.loads((FIXTURES/"rapidracer-development.ctree.json").read_text()))
        manifest=json.loads((FIXTURES/"rapidracer-development.manifest.json").read_text())
        manifest["solver"]={"node":6,"variables":["address"],"mips":{"op":"add","args":[{"var":"address"},{"const":4}]},"preconditions":[]}
        result=verify(document,manifest)
        self.assertIn(result["status"],("unavailable","proved"))
        self.assertEqual(result["pass"],result["status"]=="proved")


if __name__=="__main__":
    unittest.main()
