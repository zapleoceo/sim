"""Wire-only compaction of equivalent reply action branches, prior to Broker inlining."""
from __future__ import annotations

from copy import deepcopy
from typing import Any


def _media_branch(definition: dict[str, Any], kind: str) -> dict[str, Any] | None:
    branch = deepcopy(definition)
    # Only the known type names, explanatory prose and enum tag differ today. Never
    # discard an unexpected annotation/constraint: a future shape change disables folding.
    if kind == "photo":
        if branch.pop("description", "") != (
                "Send a ready photo (`media_id` from the catalog) or generate a new one "
                "(`generate`)."):
            return None
        caption = branch["properties"]["caption"]
        if caption.pop("description", "") != "Text under the photo.":
            return None
    if branch.pop("title", None) != ("PhotoAction" if kind == "photo" else "VideoAction"):
        return None
    tag = branch["properties"]["type"]
    if "enum" in tag or tag.pop("const", None) != kind:
        return None
    tag["enum"] = ["photo", "video"]
    return branch


def compact_media_union(schema: dict[str, Any]) -> None:
    """Factor the photo/video variants iff all wire constraints after tag substitution agree.

    This changes neither ReplyPlan validation nor the model's accepted document language:
    the old branches were disjoint by their required type tag. Video notes (no caption)
    and all other branches stay separate. Unknown upstream shapes fall back unchanged.
    """
    try:
        defs = schema["$defs"]
        items = schema["properties"]["messages"]["items"]
        choices = items["oneOf"]
    except KeyError:
        return
    photo_ref, video_ref = ({"$ref": "#/$defs/PhotoAction"}, {"$ref": "#/$defs/VideoAction"})
    if choices.count(photo_ref) != 1 or choices.count(video_ref) != 1:
        return
    try:
        folded = _media_branch(defs["PhotoAction"], "photo")
        other = _media_branch(defs["VideoAction"], "video")
    except KeyError:
        return
    if folded is None or folded != other or "type" not in folded.get("required", []):
        return
    folded["description"] = (
        "Send a ready photo or video (`media_id` from the catalog), or generate one (`generate`)."
    )
    folded["properties"]["caption"]["description"] = "Text under the photo or video."
    name = "PhotoOrVideoAction"
    if name in defs:
        return
    defs[name] = folded
    link = f"#/$defs/{name}"
    choices[choices.index(photo_ref)] = {"$ref": link}
    choices.remove(video_ref)
    if "discriminator" in items:
        items["discriminator"]["mapping"].update(photo=link, video=link)
