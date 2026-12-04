from cha_bagan.domain.services.lifecycle import CommandError


class SimulatedCluster:
    def apply(self, target: dict, plan: dict) -> dict:
        expected = {item["path"]: item["expected"] for item in plan["diff"]}
        if target["revision"] != plan["revision"] or any(target["fields"].get(k) != v for k, v in expected.items()):
            raise CommandError("TARGET_DRIFT", "Simulated target fields or revision changed after planning.")
        restored = {item["path"]: item["restore"] for item in plan["diff"]}
        return {"revision": target["revision"], "fields": {**target["fields"], **restored}}
