from copy import deepcopy

from sim.adapters.broker.blocks import response_format
from sim.domain.plan import ReplyPlan, reply_plan_schema
from sim.domain.reply_schema import compact_media_union


def test_broker_reply_wire_accepts_exactly_the_same_objects() -> None:
    current = reply_plan_schema()
    # Restore just the action union from the canonical Pydantic schema (pre-compaction).
    former = deepcopy(current)
    former["properties"]["messages"] = ReplyPlan.model_json_schema()["properties"]["messages"]
    before = response_format(former, "reply")
    after = response_format(current, "reply")
    old_union = before["json_schema"]["schema"]["properties"]["messages"]["items"].pop("oneOf")
    new_union = after["json_schema"]["schema"]["properties"]["messages"]["items"].pop("oneOf")
    assert before == after  # all non-action grammar, root keys and Broker metadata
    expanded = []
    for branch in new_union:
        tag = branch["properties"]["type"]
        if tag.get("enum") != ["photo", "video"]:
            expanded.append(branch)
            continue
        for kind in ("photo", "video"):
            single = deepcopy(branch)
            single["properties"]["type"].pop("enum")
            single["properties"]["type"]["const"] = kind
            expanded.append(single)
    assert len(old_union) == len(new_union) + 1
    assert len(expanded) == len(old_union)
    for branch in [*old_union, *expanded]:
        if branch["properties"]["type"].get("const") in ("photo", "video"):
            assert "type" in branch["required"]
            branch.pop("description", None)
            branch["properties"]["caption"].pop("description", None)
    assert expanded == old_union  # constraints, fields, tags, order, generation spec, other media


def test_future_asymmetric_constraints_disable_folding() -> None:
    schema = ReplyPlan.model_json_schema()
    schema["$defs"]["VideoAction"]["properties"]["caption"]["maxLength"] = 500
    original = deepcopy(schema)
    compact_media_union(schema)
    assert original == schema


def test_future_extra_guidance_is_not_discarded() -> None:
    schema = ReplyPlan.model_json_schema()
    schema["$defs"]["VideoAction"]["description"] = "New provider rule for video."
    original = deepcopy(schema)
    compact_media_union(schema)
    assert original == schema
