import copy, importlib.util, json, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
spec=importlib.util.spec_from_file_location("ir_codes",ROOT/"tools/generate-ir-codes.py")
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
class CodeTests(unittest.TestCase):
    def test_generated_and_bounds(self):
        obj=json.loads((ROOT/"config/ir-codes.json").read_text(encoding="utf-8"))
        self.assertEqual(module.generate(obj),(ROOT/"main/ir_codes_generated.h").read_text(encoding="utf-8"))
        code=obj["codes"][0];self.assertEqual(sum(map(abs,code["signed_pulses_us"])),68148)
        self.assertEqual(len(code["signed_pulses_us"]),67)
        for changes in ({"carrier_hz":40000},{"semantics":"turn_on"},{"id":True},{"signed_pulses_us":[1]*67},{"signed_pulses_us":[9000,-4500]*300}):
            bad=copy.deepcopy(obj);bad["codes"][0].update(changes)
            with self.assertRaises(ValueError):module.generate(bad)
if __name__=="__main__":unittest.main()
