"""The prompt of every generated photo, video and video note — ONE builder (docs/persona-life.md,
«Сцена и непрерывность»).

What the picture shows comes from code, not from the reply model:
- who: her appearance text (`persona.appearance`) and the identity references;
- where, in what clothes, in what light, who is around: the scene card of this moment;
- how it is taken: the shot type chosen by code (`choose_shot`) and the angle the reply model
  chose (`generate.framing`, kept only where the shot can give it: `fit_framing`);
- continuity: the latest photos of the same event are extra references, «same room, same
  clothes as this photo»;
- her constant details (`persona.life.look`: nails, earrings, jewellery…) on every picture;
- her home is one apartment: the room's description, its fixed layout, lamps and window view,
  and its photos as references — the one the owner pinned, the first and the latest («the same
  room»), so she is never in a new flat (sim/services/life/home.py).
The reply model's own `prompt` is used only for her pose, action, expression and mood; it can
not move her to another place or change her clothes. Explicit negatives forbid a second phone
and extra hands (seen in production)."""
from __future__ import annotations

import re
from typing import Literal

from sim.domain.activity import after_sport, cannot_film, hands_busy, on_the_move
from sim.domain.grammar import gendered
from sim.domain.life import Ambience, BusyLevel, Home, Look, Room
from sim.domain.scene import (
    DISTANT_FRAMINGS,
    VIEW_FRAMINGS,
    Camera,
    CameraHold,
    Framing,
    Light,
    SceneCard,
    ShotType,
)

APPEARANCE_REFS = 4
CONTINUITY_REFS = 2
# The owner's reference photo of the room (if pinned), the first and the latest photo of it.
ROOM_REFS = 3
LANGUAGE_NAMES = {"ru": "Russian", "uk": "Ukrainian", "en": "English", "de": "German",
                  "es": "Spanish", "fr": "French", "it": "Italian", "pl": "Polish"}

SHOT_LINES = {
    ShotType.FRONT_SELFIE: (
        "Shot: a selfie taken with ⟨her|his⟩ phone's front camera held at arm's length. The "
        "phone itself is NOT visible in the picture; one of ⟨her|his⟩ hands may be out of "
        "frame."),
    ShotType.MIRROR_SELFIE: (
        "Shot: a mirror selfie. ⟨Her|His⟩ one phone is visible only in the mirror reflection, "
        "held in one hand."),
    ShotType.TAKEN_BY_OTHER: (
        "Shot: a casual phone photo of ⟨her|him⟩ taken by {who}, who is not in the picture. "
        "⟨She|He⟩ is not holding a phone."),
    ShotType.VIEW: (
        "Shot: a casual photo taken with ⟨her|his⟩ phone's rear camera of what ⟨she|he⟩ sees "
        "right now. ⟨She|He⟩ is NOT in the picture — at most ⟨her|his⟩ hand, knees or feet at "
        "the edge of the frame."),
    ShotType.TIMER: (
        "Shot: taken with ⟨her|his⟩ own phone on a self-timer, propped up on something nearby; "
        "nobody else is there and ⟨she|he⟩ is not holding a phone."),
}
# The angle (the owner, 2026-12-06: from the arm, above, the side, the mirror, full length by a
# friend, the back, from far; a view close, far, from above, from the side).
PERSON_FRAMING = {
    Framing.CLOSE: "Framing: a close-up of ⟨her|his⟩ face and shoulders.",
    Framing.HALF: "Framing: from the waist up.",
    Framing.FULL: "Framing: full length — ⟨she|he⟩ is seen from head to feet.",
    Framing.BACK: ("Framing: from behind — ⟨her|his⟩ back to the camera, the face turned away or "
                   "half-turned over the shoulder."),
    Framing.FAR: ("Framing: from a distance — ⟨she|he⟩ is small in the frame, the place around "
                  "takes most of it."),
    Framing.ABOVE: "Framing: from above, a high angle looking down at ⟨her|him⟩.",
    Framing.SIDE: "Framing: from the side, ⟨her|his⟩ profile.",
}
VIEW_FRAMING = {
    Framing.CLOSE: "Framing: close up on it, filling the frame.",
    Framing.FAR: "Framing: a wide shot from a distance, the whole scene in the frame.",
    Framing.ABOVE: "Framing: from above, looking straight down at it.",
    Framing.SIDE: "Framing: from the side, at an angle.",
}
# «Пришли кадр с телека» (owner, 2026-12-06): the persona refused three times, the generator
# could only draw her. A view photo shows the place without her. Screens are as sharp as in
# life (the owner, 2026-12-06: «Убери размытие экрана… дай полный доступ»).
VIEW_SCREENS = ("Any TV, monitor or phone screen in the picture shows its picture sharp and "
                "clear, as a phone camera sees a real screen: what the prompt says is on it. A "
                "named film is shown by a scene in its spirit — its setting, characters, genre "
                "and mood — a new scene each time. Every face on a screen is invented and "
                "clearly unlike the film's real actors or any real person.")
# The film she «saw the other day» (sim/services/life/films.py): one truth per turn, the screen
# shows the film she names (the owner, 2026-12-07: «Джентльмены» in words, a romcom on the TV).
SCREEN_FILM = "If a TV or another screen in the picture shows a film, it is {film}."
# The owner, 2026-12-07: sunglasses on at night in his room. The look lists them for the street.
INDOORS_NIGHT = ("Indoors or at night: no sunglasses on the eyes and no bag or backpack on "
                 "⟨her|him⟩, whatever the constant details or the outfit say.")
# The owner, 2026-12-06: «Кто так смотрит фильмы издалека?» — a film is shot from where one
# watches it, close.
VIEW_SCREEN_SPOT = ("A film or show on a screen is shot from where ⟨she|he⟩ watches it (the bed, "
                    "the sofa, the chair), close: the screen fills most of the frame; "
                    "⟨her|his⟩ knees or a blanket may show at the bottom edge.")
VIEW_QUALITY = ("Quality: an ordinary amateur smartphone photo, not a professional shoot — "
                "slightly imperfect casual framing (a little tilt or off-centre), light JPEG "
                "compression.")
VIEW_NEGATIVE = ("Avoid: ⟨her|his⟩ face or body in the picture, ⟨her|his⟩ reflection in a mirror "
                 "or a screen, text and watermarks.")
VIEW_CONTINUES = ("The video continues this photo: the same place and light through ⟨her|his⟩ "
                  "phone's rear camera, the phone moves a little in ⟨her|his⟩ hand; ⟨she|he⟩ "
                  "is not in the frame.")
SELFIE_FRAMING = (
    "Vertical selfie video filmed handheld on ⟨her|his⟩ phone's front camera at arm's length — "
    "not on a gimbal, a tripod or a stand; the phone itself is not visible. ⟨She|He⟩ mostly "
    "looks into the lens and the frame follows ⟨her|his⟩ hand. Natural light of the place "
    "⟨she|he⟩ is in, casual and warm.")
PROPPED_FRAMING = (
    "Vertical video filmed on ⟨her|his⟩ phone's front camera propped up on a nearby surface at "
    "chest height (leaning against the wall, a cup or a stand); the frame is static, not "
    "handheld; the phone itself is not visible. ⟨Her|His⟩ hands are busy with what ⟨she|he⟩ is "
    "doing; ⟨she|he⟩ glances and leans toward the lens while talking. Natural light of the "
    "place, casual and warm.")
PHOTO_CONTINUES = ("The video continues this photo: the same ⟨woman|man⟩, the same place, the "
                   "same clothes and light.")
LIGHT_WORDS = {
    Light.MORNING_DAYLIGHT: ("soft morning daylight", "soft morning daylight"),
    Light.DAYLIGHT: ("natural daylight from the window", "natural daylight"),
    Light.GOLDEN_HOUR: ("warm low evening sun through the window", "warm low evening sun"),
    Light.EVENING_LAMP: ("warm lamp light, dark outside the window", "dusk and street lights"),
    Light.NIGHT: ("dim warm night light, a single lamp", "night, street lights"),
}
AMBIENCE_SOUNDS = {
    Ambience.NONE: "quiet, only ⟨her|his⟩ voice",
    Ambience.QUIET_HOME: "quiet room tone",
    Ambience.KITCHEN: "soft kitchen sounds, a fridge hum",
    Ambience.STREET: "distant street traffic",
    Ambience.PARK: "light wind and birds",
    Ambience.CAFE: "soft cafe chatter in the background",
    Ambience.CAR: "low car engine hum",
    Ambience.TRANSPORT: "tram rumble and quiet passengers",
    Ambience.OFFICE: "quiet office hum",
}
# Ordinary phone quality instead of a studio look (owner's request): generated media must look
# like what a real person sends, not like an advert.
PHONE_PHOTO = (
    "Quality: an ordinary amateur smartphone photo, not a professional shoot — no studio "
    "lighting, no retouching, natural skin texture with pores and small imperfections, "
    "slightly imperfect casual framing (a little tilt or off-centre), mild front-camera "
    "wide-angle distortion, light JPEG compression.")
PHONE_VIDEO = (
    "Quality: an ordinary smartphone clip, not a cinematic shot — no stabilizer, no studio "
    "light, autofocus and auto-exposure adjusting a little as ⟨she|he⟩ moves.")
LIGHT_QUALITY = {
    Light.EVENING_LAMP: "low indoor light: visible noise and grain, slightly soft focus, "
                        "warm uneven lamp light",
    Light.NIGHT: "very low light: strong noise and grain, soft focus, a single dim lamp",
    Light.DAYLIGHT: "window light: a slightly overexposed window, uneven shadows",
    Light.MORNING_DAYLIGHT: "soft morning light, slightly flat colours",
    Light.GOLDEN_HOUR: "low sun: lens flare, one side of the face in shadow",
}
# Video models smooth the camera by default: a video note came out as if from a gimbal (owner,
# 2026-11-22). The motion of a real hand is spelled out, and «not smooth» said in so many words.
HANDHELD_MOTION = (
    "Camera motion: clearly handheld and unstabilized — a constant small shake of ⟨her|his⟩ "
    "hand, the frame drifts and wobbles, ⟨her|his⟩ face slides a little off-centre and back, "
    "the horizon tilts a few degrees and corrects, small jerky reframes when ⟨she|he⟩ shifts "
    "⟨her|his⟩ grip; autofocus briefly hunts when ⟨she|he⟩ moves. Not smooth, not a gimbal or "
    "drone shot.")
SHOW_AROUND = (
    "Partway through ⟨she|he⟩ turns the phone away from ⟨her|his⟩ face to show what ⟨she|he⟩ is "
    "talking about — a quick, slightly blurry pan to it, a second or two on it, then a pan back "
    "to ⟨her|his⟩ face.")
SHOW_WORDS = re.compile(
    r"\b(show|showing|shows|pans?|turns? the (phone|camera)|look around|around (her|him))\b|"
    r"показ|покажу|вокруг|повора[чк]ива|перевод[ия]т? (камеру|кадр)|вид из окна",
    re.IGNORECASE)
PROPPED_MOTION = ("The phone stands still but the frame is slightly crooked; exposure shifts "
                  "when ⟨she|he⟩ leans in or moves away.")


def realism_lines(scene: SceneCard | None, *, video: bool,
                  camera: Camera | None = None) -> list[str]:
    """How ordinary the picture looks, from the scene: low light gives grain, walking gives a
    bounce or a little motion blur, right after a run she is flushed and out of breath."""
    lines = [PHONE_VIDEO if video else PHONE_PHOTO]
    if scene is None:
        if video and (camera is None or camera.hold != CameraHold.PROPPED):
            lines.append(HANDHELD_MOTION)
        return lines
    lines.append(f"Light quality: {LIGHT_QUALITY[scene.light]}.")
    activity = scene.activity.lower()
    moving = on_the_move(activity)
    if after_sport(activity):
        lines.append("⟨She|He⟩ has just finished running: flushed cheeks, messy hair, a little "
                     "sweat" + (", out of breath, speaking with short pauses." if video
                                else "."))
    if video:
        hold = camera.hold if camera is not None else None
        if hold == CameraHold.PROPPED:
            lines.append(PROPPED_MOTION)
        else:
            lines.append(HANDHELD_MOTION + (" The frame bounces with ⟨her|his⟩ steps." if moving
                                            else ""))
    elif moving:
        lines.append("A little motion blur: ⟨she|he⟩ is on the move.")
    return lines


# Production: a reference collage showed her with two friends and with gold hoops, bracelets and
# a watch — the face drifted and the jewellery fought the constant details. Only she is taken.
IDENTITY = ("The same ⟨woman|man⟩ as in the first {n} reference image(s): the same face, eye "
            "colour, hair and build. Take only ⟨her|his⟩ face, hair and build from them — not "
            "their jewellery, clothes or background; if a reference shows several people, "
            "⟨she|he⟩ is the ⟨woman|man⟩ who appears in all of them.")
# The owner (2026-12-06): «все детали очень важны: очки, обувь, сумка». A wardrobe look with its
# photo (`life.wardrobe[].media_id`) sends the photo: the clothes come from it, not only from text.
OUTFIT_REFS_LINE = (
    "Reference image(s) {first}–{last}: ⟨her|his⟩ outfit — wear exactly these clothes, shoes, "
    "glasses, bag and accessories, in the same colours, prints and fit; take only the outfit "
    "from them, not the face, pose, place or light.")
CONTINUITY = ("Reference image(s) {first}–{last}: the same room and the same clothes as this "
              "photo — keep the place and the outfit exactly as there.")
CONTINUITY_CLOTHES = (
    "Reference image(s) {first}–{last}: the same clothes as in this photo (⟨she|he⟩ is "
    "somewhere else now) — keep the outfit exactly as there.")
LOOK_LABELS = {"nails": "nails (manicure)", "earrings": "earrings",
               "jewelry": "jewellery and watch", "hair": "hair styling", "other": "also"}
LOOK_LINE = ("Constant details, exactly the same on every photo and video of ⟨her|him⟩ — do not "
             "change, add or remove them: {details}.")
LOOK_SAME = ("⟨Her|His⟩ manicure, earrings and jewellery are exactly the same as in the reference "
             "images; do not invent new ones.")
VIDEO_LOOK = ("⟨Her|His⟩ manicure, earrings and jewellery stay exactly as in the first frame"
              "{details}.")
HOME_PLACE_LINE = ("Place: ⟨her|his⟩ own apartment — {room}{room_details}. The apartment: "
                   "{home}.")
# Production: the desk moved, the lamp changed its model and the view out of the window was new
# on each photo of the same room. These three are spelled out apart and called fixed.
ROOM_FIXED_LINES = {
    "layout": "Room layout, fixed — the furniture stands exactly so: {}.",
    "lamps": "Lamps in this room, exactly these and no other lamps: {}.",
    "window_view": "Outside the window, always this same view: {}.",
}
ROOM_REFS_LINE = (
    "Reference image(s) {first}–{last}: this same room of ⟨her|his⟩ apartment — keep the "
    "walls, floor, furniture and where it stands, the lamps, the windows and the view out of "
    "them, textiles and decor exactly as there; take only the room from them, not ⟨her|his⟩ "
    "clothes or pose. Show only what these photos show: never add walls, windows, doors "
    "or furniture that are not in them; if the asked part of the room is not in them, take "
    "the picture from the viewpoint of the closest reference photo. Whatever a screen shows "
    "in them is not copied.")
FIXED_SCENE = ("The place, the clothes and the light above are fixed; ignore any other place "
               "or clothes mentioned in the pose line.")
NEGATIVE = ("Avoid: a second phone, a phone in the other hand, extra hands or fingers, a "
            "different person from the references, text and watermarks.")
VIDEO_NEGATIVE = "No second phone and no extra hands in the frame."
SPEECH_LINE = ("⟨She|He⟩ says in {language}, exactly: «{speech}». ⟨Her|His⟩ lips are in sync "
               "with the words.")
VIEW_SPEECH_LINE = ("⟨Her|His⟩ voice is heard from behind the camera, in {language}, exactly: "
                    "«{speech}». ⟨She|He⟩ is never seen.")
NO_OVERLAYS = "No subtitles, no music, no text on screen."

Stage = Literal["image", "video"]


def camera_for(scene: SceneCard | None) -> Camera:
    """How she can film a video note right now, with the reason (docs/persona-life.md). Without
    a scene: handheld, the usual way."""
    if scene is None:
        return Camera(CameraHold.HANDHELD, "обычный кружок с руки")
    activity = scene.activity.lower()
    if cannot_film(activity) or scene.busy == BusyLevel.AWAY:
        return Camera(CameraHold.IMPOSSIBLE,
                      f"сейчас: {scene.activity} — снять кружок нельзя")
    if hands_busy(activity):
        return Camera(CameraHold.PROPPED,
                      f"телефон прислонён, руки заняты: {scene.activity}")
    return Camera(CameraHold.HANDHELD, f"кружок с руки: {scene.activity}")


def indoors_or_night(scene: SceneCard | None) -> bool:
    """Sunglasses and a bag stay off: at home, indoors, after sunset."""
    return scene is not None and (scene.indoors or scene.light in (Light.EVENING_LAMP,
                                                                   Light.NIGHT))


def choose_shot(scene: SceneCard | None, hint: str, *, spoken: bool,
                framing: str = "") -> ShotType:
    """A view (what she sees, she is not in it) when asked — also a video note or a spoken
    video: she talks behind the camera. Any other spoken video is a front selfie. A photo «by
    someone» — and a selfie asked full length, from the back or from far, which an arm can not
    reach — is taken by someone from the scene, or by her phone on a self-timer when nobody is
    near; a mirror selfie or a self-timer when asked; otherwise a front selfie."""
    if hint == "view":
        return ShotType.VIEW
    if spoken:
        return ShotType.FRONT_SELFIE
    if hint == "by_other" or (hint in ("", "selfie") and framing in DISTANT_FRAMINGS):
        near = scene is not None and bool(scene.with_whom)
        return ShotType.TAKEN_BY_OTHER if near else ShotType.TIMER
    if hint == "timer":
        return ShotType.TIMER
    if hint == "mirror":
        return ShotType.MIRROR_SELFIE
    return ShotType.FRONT_SELFIE


def fit_framing(shot: ShotType, framing: str) -> Framing | None:
    """The asked angle where this shot can give it: a view has no back and no full length; a
    front selfie at arm's length has no full length, back or far (choose_shot moved those)."""
    try:
        value = Framing(framing)
    except ValueError:
        return None
    if shot == ShotType.VIEW:
        return value if value in VIEW_FRAMINGS else None
    if shot == ShotType.FRONT_SELFIE and value in DISTANT_FRAMINGS:
        return None
    return value


def look_text(look: Look | None) -> str:
    """«nails (manicure): short almond, nude-pink; earrings: small gold hoops»."""
    if look is None:
        return ""
    return "; ".join(f"{LOOK_LABELS[key]}: {value}" for key, value in look.details())


def _place_line(scene: SceneCard, room: Room | None, home: Home | None) -> str:
    if room is not None:
        details = " ".join(room.details.split())
        flat = " ".join(home.details.split()) if home is not None else ""
        return HOME_PLACE_LINE.format(room=room.name,
                                      room_details=f": {details}" if details else "",
                                      home=flat or scene.place_details or "the same as always")
    where = scene.place + (f" — {scene.place_details}" if scene.place_details else "")
    return f"Place: {where}."


def _scene_lines(scene: SceneCard, shot: ShotType, *, video: bool, room: Room | None = None,
                 home: Home | None = None) -> list[str]:
    light = LIGHT_WORDS[scene.light][0 if scene.indoors else 1]
    lines = [_place_line(scene, room, home)]
    if room is not None:
        lines += [ROOM_FIXED_LINES[key].format(value) for key, value in room.fixed()]
        if room.strict_reference:
            lines.append("Treat the room references as one fixed physical set, not inspiration. "
                         "Keep each piece of furniture, lamp and its mounting point, wall, door, "
                         "window and the exterior landmarks in the same relation to each other. "
                         "Do not mirror the set or import backgrounds from person/outfit photos. "
                         "Only viewpoint, occlusion and lighting may change. Do not invent an "
                         "unreferenced corner; crop to the documented part if needed.")
    if shot != ShotType.VIEW:            # a view: she is not in it, only the place and light
        lines += [f"⟨She|He⟩ is: {scene.activity}.",
                  f"⟨She|He⟩ wears: {scene.outfit} — exactly this outfit."]
    lines.append(f"Light: {light}.")
    if scene.with_whom and shot not in (ShotType.TAKEN_BY_OTHER, ShotType.VIEW):
        lines.append(f"With ⟨her|him⟩ now: {', '.join(scene.with_whom)} "
                     "(they may stay out of frame).")
    if video:
        lines.append(f"Sound: {AMBIENCE_SOUNDS[scene.ambience]}.")
    return lines


def media_prompt(*, stage: Stage, action: str, scene: SceneCard | None, shot: ShotType,
                 appearance: str = "", identity_refs: int = 0, continuity_refs: int = 0,
                 speech: str = "", language: str = "", round_note: bool = False,
                 camera: Camera | None = None, continuity_same_place: bool = True,
                 look: Look | None = None, room: Room | None = None, home: Home | None = None,
                 room_refs: int = 0, outfit_refs: int = 0, gender: str = "",
                 framing: Framing | None = None, film: str = "") -> str:
    """The Broker prompt: `image` = the photo (also the first frame of a video), `video` = the
    clip made from that photo. References go in this order: identity, the wardrobe look's photo
    (`outfit_refs`), continuity, the room of her apartment (home.home_room, `room_refs`).
    `gender` = persona.gender: «he» or «she» in the prompt (sim/domain/grammar.py). `framing` =
    the angle (`fit_framing`); a video keeps the angle of its first frame. `film` — the film
    she saw the other day («Брат» (1997)), what a screen in the picture shows."""
    return gendered(_media_prompt(
        stage=stage, action=action, scene=scene, shot=shot, appearance=appearance,
        identity_refs=identity_refs, continuity_refs=continuity_refs, speech=speech,
        language=language, round_note=round_note, camera=camera,
        continuity_same_place=continuity_same_place, look=look, room=room, home=home,
        room_refs=room_refs, outfit_refs=outfit_refs, framing=framing, film=film), gender)


def _media_prompt(*, stage: Stage, action: str, scene: SceneCard | None, shot: ShotType,
                  appearance: str, identity_refs: int, continuity_refs: int, speech: str,
                  language: str, round_note: bool, camera: Camera | None,
                  continuity_same_place: bool, look: Look | None, room: Room | None,
                  home: Home | None, room_refs: int, outfit_refs: int,
                  framing: Framing | None, film: str) -> str:
    action = " ".join(action.split())
    details = look_text(look)
    if stage == "video":
        return _video(action, scene, shot, speech=speech, language=language,
                      round_note=round_note, camera=camera or camera_for(scene),
                      details=details, room=room, home=home)
    if shot == ShotType.VIEW:
        return _view_photo(action, scene, room=room, home=home, room_refs=room_refs,
                           framing=framing, film=film)
    lines = [IDENTITY.format(n=identity_refs) if identity_refs
             else "A photo of ⟨a young woman|a man⟩."]
    if appearance.strip():
        lines.append(f"⟨Her|His⟩ appearance (keep exactly): {' '.join(appearance.split())}")
    lines.append(LOOK_LINE.format(details=details) if details else LOOK_SAME)
    if indoors_or_night(scene):
        lines.append(INDOORS_NIGHT)
    who = ", ".join(scene.with_whom) if scene is not None and scene.with_whom else "a friend"
    lines.append(SHOT_LINES[shot].format(who=who))
    if framing is not None and framing in PERSON_FRAMING:
        lines.append(PERSON_FRAMING[framing])
    if scene is not None:
        lines += _scene_lines(scene, shot, video=False, room=room, home=home)
    if film:
        lines.append(SCREEN_FILM.format(film=film))
    if outfit_refs:
        lines.append(OUTFIT_REFS_LINE.format(first=identity_refs + 1,
                                             last=identity_refs + outfit_refs))
    before = identity_refs + outfit_refs          # the continuity photos come after these
    if continuity_refs:
        template = CONTINUITY if continuity_same_place else CONTINUITY_CLOTHES
        lines.append(template.format(first=before + 1, last=before + continuity_refs))
    if room is not None and room_refs:
        first = before + continuity_refs + 1
        lines.append(ROOM_REFS_LINE.format(first=first, last=first + room_refs - 1))
    lines.append(f"Pose, action and expression: {action}")
    lines += realism_lines(scene, video=False)
    if scene is not None:
        lines.append(FIXED_SCENE)
    lines.append(NEGATIVE)
    return "\n".join(lines)


def _view_photo(action: str, scene: SceneCard | None, *, room: Room | None, home: Home | None,
                room_refs: int, framing: Framing | None = None, film: str = "") -> str:
    """What she sees, she is not in it: the place and light of her scene, no face or clothes
    references (generation.py drops them for a view)."""
    lines = [SHOT_LINES[ShotType.VIEW]]
    if framing is not None and framing in VIEW_FRAMING:
        lines.append(VIEW_FRAMING[framing])
    if scene is not None:
        lines += _scene_lines(scene, ShotType.VIEW, video=False, room=room, home=home)
        lines.append(f"Light quality: {LIGHT_QUALITY[scene.light]}.")
    if room is not None and room_refs:
        lines.append(ROOM_REFS_LINE.format(first=1, last=room_refs))
    lines += [f"What is in the picture: {action}", VIEW_SCREENS, VIEW_SCREEN_SPOT]
    if film:
        lines.append(SCREEN_FILM.format(film=film))
    lines += [VIEW_QUALITY, VIEW_NEGATIVE]
    return "\n".join(lines)


def _video(action: str, scene: SceneCard | None, shot: ShotType, *, speech: str, language: str,
           round_note: bool, camera: Camera, details: str = "", room: Room | None = None,
           home: Home | None = None) -> str:
    words = " ".join(speech.split())
    view = shot == ShotType.VIEW
    # A view is her rear camera on what she sees — a video note too: she talks behind it. Any
    # other video note or video in which she speaks is filmed by her for this person: in her
    # hand, or propped up when her hands are busy (camera_for).
    if view:
        framing = VIEW_CONTINUES
    elif round_note or words:
        framing = PROPPED_FRAMING if camera.hold == CameraHold.PROPPED else SELFIE_FRAMING
    else:
        framing = PHOTO_CONTINUES
    lines = [framing, f"Scene: {action}"]
    if scene is not None:
        lines += _scene_lines(scene, shot, video=True, room=room, home=home)
    if not view:
        lines.append(VIDEO_LOOK.format(details=f" ({details})" if details else ""))
    if words:
        lines.append((VIEW_SPEECH_LINE if view else SPEECH_LINE).format(
            language=LANGUAGE_NAMES.get(language, "the chat language"), speech=words))
    lines += realism_lines(scene, video=True, camera=None if view else camera)
    if ((round_note or words) and not view and camera.hold != CameraHold.PROPPED
            and SHOW_WORDS.search(action)):
        lines.append(SHOW_AROUND)
    lines += [NO_OVERLAYS, VIDEO_NEGATIVE]
    return "\n".join(lines)
