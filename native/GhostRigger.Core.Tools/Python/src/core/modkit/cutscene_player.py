"""Sample a chosen dialogue route against a read-only KOTOR area."""

from __future__ import annotations

from bisect import bisect_right
from copy import copy
from dataclasses import dataclass
from math import atan2, cos, degrees, hypot, isfinite, radians, sin
from types import SimpleNamespace
from typing import Any, Callable

from pykotor.resource.formats.gff import GFF, GFFFieldType, GFFList, GFFStruct, bytes_gff, read_gff
from pykotor.resource.type import ResourceType
from utility.common.geometry import Vector3, Vector4

from src.core.animation.animation_engine import AnimationEngine, SuperModelResolver, evaluate_aurora_animation_pose
from src.core.modules.authored_module_objects import (
    GIT_STRUCT_ID_CAMERA, AuthoredCameraInstance, camera_heading_degrees, camera_orientation_for_heading,
)
from src.core.modules.map_studio_pie import attach_map_studio_pie_actor, prepare_map_studio_pie_actor_hierarchy
from src.core.modules.map_studio_pie_creatures import (
    build_map_studio_pie_creature_plan, play_map_studio_pie_safe_idle, prepare_map_studio_pie_creature_actor_artifacts,
)
from src.core.modules.map_studio_pie_dialogue import (
    load_map_studio_pie_dialogue_animation_policies, map_studio_pie_dialogue_line_interval,
)
from src.core.modules.map_studio_pie_dialogue_camera import solve_map_studio_pie_dialogue_camera
from src.core.modules.map_studio_scene_animations import scene_animation_clip_candidates
from src.core.modules.map_studio_stock_content_preview import (
    TemplateModelResolver, build_map_studio_combined_preview_model, load_kotor_model_from_bytes,
)
from src.core.modules.stock_module_importer import git_gff_to_placement, lyt_room_positions_from_resource
from src.math.transform_math import multiply_quaternions, rotate_vector
from src.systems.bas.preview_composer import build_bas_preview_model

from .dialogue_audit import DialogueLibrary
from .dialogue_sim import Dialogue, Node, Route, resref
from .save_game import _set

Vec3 = tuple[float, float, float]
_UP = (0.0, 0.0, 1.0)


def _fields(struct: GFFStruct) -> dict[str, Any]:
    return {name: value for name, _kind, value in struct}


def _add(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _direction(heading: float, elevation: float, distance: float = 1.0) -> Vec3:
    yaw, pitch = radians(heading), radians(elevation)
    return (distance * cos(pitch) * cos(yaw), distance * cos(pitch) * sin(yaw), distance * sin(pitch))


def _fov(value: float | None, default: float = 45.0) -> float:
    return float(value) if value and 1 <= value <= 179 else default


@dataclass(frozen=True)
class Camera:
    position: Vec3
    target: Vec3
    up: Vec3 = _UP
    fov: float = 45.0


def placed_camera(placement: AuthoredCameraInstance, fov: float | None = None, height: float = 0.0) -> Camera:
    orientation = placement.orientation
    heading = camera_heading_degrees(orientation)
    eye = _add(placement.position, (0.0, 0.0, placement.height + height))
    direction = _direction(heading, placement.pitch - 90.0)
    return Camera(eye, _add(eye, direction), _direction(heading, placement.pitch),
                  _fov(fov, _fov(placement.field_of_view)))


def append_static_camera(git: GFF, node: GFFStruct, view: Camera) -> AuthoredCameraInstance:
    """Add a fresh GIT camera so other dialogue nodes keep their existing shots."""
    direction = tuple(target - eye for target, eye in zip(view.target, view.position))
    if not all(isfinite(value) for value in (*view.position, *direction, view.fov)) or not hypot(*direction):
        raise ValueError("The viewport camera has an invalid position or direction.")
    cameras = _fields(git.root).get("CameraList")
    if cameras is None:
        cameras = git.root.set_list("CameraList", GFFList())
    if not isinstance(cameras, GFFList):
        raise ValueError("The area's CameraList is invalid.")
    used = {row.get_int32("CameraID", -1) for row in cameras}
    camera_id = next((identifier for identifier in range(1, 32768) if identifier not in used), None)
    if camera_id is None:
        raise ValueError("The area has no free dialogue camera IDs.")
    x, y, z = direction
    orientation = camera_orientation_for_heading(degrees(atan2(y, x)))
    pitch = 90.0 + degrees(atan2(z, hypot(x, y)))
    item = cameras.add(GIT_STRUCT_ID_CAMERA)
    item.set_int32("CameraID", camera_id)
    item.set_vector3("Position", Vector3(*view.position))
    item.set_vector4("Orientation", Vector4(*orientation))
    item.set_single("Pitch", pitch)
    item.set_single("Height", 0.0)
    item.set_single("FieldOfView", view.fov)
    item.set_single("MicRange", 0.0)
    field_types = {name: kind for name, kind, _value in node}
    _set(node, "CameraAngle", field_types.get("CameraAngle", GFFFieldType.UInt32), 6)
    _set(node, "CameraID", field_types.get("CameraID", GFFFieldType.Int32), camera_id)
    for field in ("CameraAnimation", "CamFieldOfView", "CameraFOV", "CamHeightOffset", "TarHeightOffset"):
        if node.exists(field):
            node.remove(field)
    return AuthoredCameraInstance(camera_id, view.position, orientation, view.fov, 0.0, 0.0, pitch)


@dataclass(frozen=True)
class StageActor:
    tag: str
    template: str
    conversation: str
    position: Vec3
    facing: float
    head: Vec3
    attachment: Any
    engine: AnimationEngine
    idle: str
    stunt: bool = False

    @property
    def id(self) -> str:
        return self.attachment.actor_id


@dataclass(frozen=True)
class ActorFrame:
    actor: StageActor
    animation: str
    time: float
    looping: bool = False
    world_position: Vec3 | None = None
    world_facing: float | None = None

    @property
    def model(self) -> Any:
        return self.actor.attachment.source_model

    @property
    def position(self) -> Vec3:
        return self.world_position if self.world_position is not None else self.actor.position

    @property
    def facing(self) -> float:
        return self.world_facing if self.world_facing is not None else self.actor.facing


@dataclass
class StageScene:
    module: str
    area: str
    git: GFF
    model: Any
    actors: tuple[StageActor, ...]
    cameras: dict[int, AuthoredCameraInstance]
    animations: dict
    dialogue_animations: dict
    notes: tuple[str, ...]
    resource: Callable[[str, ResourceType], bytes | None]


def _actor(model, body, engine, actor_id: str, tag: str, template: str, conversation: str,
           position: Vec3, facing: float, idle: str, prepared_root=None, *, stunt: bool = False) -> StageActor | None:
    attachment = attach_map_studio_pie_actor(
        model, body, position=position, facing_radians=facing, actor_id=actor_id,
        recompute_bounds=False, prepared_root=prepared_root,
        append_to_preview=not stunt, support_plane_z=0.0 if stunt else None,
        model_yaw_offset_radians=0.0 if stunt else -radians(90.0),
    )
    if attachment is None:
        return None
    # The existing actor wrapper owns the model-to-module yaw and support offset.
    queue = [(attachment.root_node, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))]
    hooks = {}
    for part, origin, rotation in queue:
        point = _add(origin, rotate_vector(rotation, part.position))
        orientation = multiply_quaternions(rotation, part.rotation)
        hooks.setdefault(part.name.casefold(), point)
        queue.extend((child, point, orientation) for child in part.children)
    head = next((hooks[name] for name in ("camerahook", "head", "headhook") if name in hooks), None)
    if head is None or head[2] - position[2] < 0.2:
        head = _add(position, (0.0, 0.0, 1.35))
    return StageActor(resref(tag), template, conversation, position, facing, head, attachment, engine, idle, stunt)


def load_stage_scene(library: DialogueLibrary, module: str, cancelled: Callable[[], bool]) -> StageScene | None:
    """Load Module Studio's room geometry and retained PIE creatures in a worker."""
    from pykotor.extract.capsule import Capsule

    archives = tuple((path, Capsule(path)) for path in library.modules.get(module, ()))
    primary = tuple(cap for path, cap in archives if path.stem.casefold() == module)
    area = next(
        (item.resname().casefold() for cap in primary for item in cap if item.restype() == ResourceType.ARE), ""
    )
    if not area:
        raise ValueError(f"{module} has no area resource.")
    manager, game = library.manager, library.game
    get_resource = getattr(manager, "get_strict", manager.get)

    def resource(name: str, kind: ResourceType) -> bytes | None:
        if not name:
            return None
        if kind in (ResourceType.ARE, ResourceType.GIT, ResourceType.IFO):
            return next((data for cap in primary if (data := cap.resource(name, kind))), None)
        if library.install and library.install._override.get(f"{name}:{kind.type_id}"):
            return get_resource(name, kind.type_id, game)
        for _path, cap in archives:
            if data := cap.resource(name, kind):
                return data
        return get_resource(name, kind.type_id, game)

    git_data = resource(area, ResourceType.GIT)
    if not git_data:
        raise ValueError(f"{module} has no {area}.git.")
    git = read_gff(git_data)
    placement = git_gff_to_placement(git.root)
    coordinates = lyt_room_positions_from_resource(resource(area, ResourceType.LYT))
    if not coordinates:
        raise ValueError(f"{module} has no usable {area}.lyt.")
    rooms = tuple(SimpleNamespace(model_resref=name, transform=SimpleNamespace(position=position))
                  for name, position in coordinates.items())
    props = tuple(SimpleNamespace(kind=kind, **vars(item))
                  for kind, items in (("door", placement.doors), ("placeable", placement.placeables)) for item in items)
    templates = tuple((name, kind.extension, data)
                      for kind, items in ((ResourceType.UTC, placement.creatures),
                                          (ResourceType.UTD, placement.doors), (ResourceType.UTP, placement.placeables))
                      for name in dict.fromkeys(item.template_resref for item in items)
                      if (data := resource(name, kind)))
    resolver = TemplateModelResolver(manager, game, template_resources=templates)

    def load_model(name: str):
        if cancelled():
            return None
        mdl = resource(name, ResourceType.MDL)
        return load_kotor_model_from_bytes(mdl, resource(name, ResourceType.MDX) or b"", resref=name) if mdl else None

    model, result = build_map_studio_combined_preview_model(
        project_name=module, game=game, rooms=rooms, placements=props, resource_manager=manager,
        model_loader=load_model, resolver=resolver,
    )
    if cancelled():
        return None
    if model is None:
        raise ValueError(f"No renderable room models were found for {module}.")
    creature_plan = build_map_studio_pie_creature_plan(
        placement, resolver, game=game, utc_reader=lambda name, _game: resource(name, ResourceType.UTC),
    )
    prepared = prepare_map_studio_pie_creature_actor_artifacts(
        creature_plan, manager, resolver, game, {}, {}, model_bytes_loader=load_kotor_model_from_bytes,
        model_composer=build_bas_preview_model, animation_engine_factory=AnimationEngine,
        hierarchy_preparer=prepare_map_studio_pie_actor_hierarchy, supermodel_configurer=SuperModelResolver.configure,
        cancel_requested=cancelled,
    )
    if cancelled():
        return None
    actors = []
    notes = [*result.warnings, *prepared.failures]
    notes.extend(warning for spec in creature_plan.specs for warning in spec.warnings)
    if prepared.total_spec_count > 64:
        notes.append("The PIE creature loader prepares the first 64 placements.")
    for item in prepared.entries:
        spec = item.spec
        actor = _actor(model, item.actor_model, item.animation_engine, spec.render.actor_id, spec.tag,
                       spec.runtime_template_resref, spec.behavior.conversation_resref, spec.position,
                       spec.facing_radians, item.animation_name, item.prepared_root)
        if actor:
            actors.append(actor)

    ifo_data = resource("module", ResourceType.IFO)
    ifo = _fields(read_gff(ifo_data).root) if ifo_data else {}
    if all(f"Mod_Entry_{axis}" in ifo for axis in "XYZ"):
        body, head = load_model("pmbam"), load_model("pmhc01")
        if body is not None:
            if head is not None:
                body = build_bas_preview_model(body_model=body, attachment_models={"head": head}, name="stage_player")
            engine = AnimationEngine(body)
            actor = _actor(model, body, engine, "stage:player", "player", "", "",
                           tuple(float(ifo[f"Mod_Entry_{axis}"]) for axis in "XYZ"),
                           atan2(ifo.get("Mod_Entry_Dir_Y", 1.0), ifo.get("Mod_Entry_Dir_X", 0.0)),
                           play_map_studio_pie_safe_idle(engine))
            if actor:
                actors.append(actor)
                notes.append("Player uses the Map Studio stand-in at the module entry. Scripted movement is unavailable.")
    actor_roots = tuple(actor.attachment.root_node for actor in actors)
    actor_root_ids = {id(root) for root in actor_roots}
    model.root_node.children = list(actor_roots) + [
        root for root in model.root_node.children if id(root) not in actor_root_ids
    ]
    model.compute_bounds()
    model._gr_bounds_prepared = True
    model._gr_render_bounds = (model.bb_min, model.bb_max)
    model.default_env_map = resref(_fields(read_gff(resource(area, ResourceType.ARE)).root).get("DefaultEnvMap"))
    return StageScene(
        module, area, git, model, tuple(actors), {int(camera.camera_id): camera for camera in placement.cameras},
        load_map_studio_pie_dialogue_animation_policies(resource("animations", ResourceType.TwoDA) or b""),
        load_map_studio_pie_dialogue_animation_policies(resource("dialoganimations", ResourceType.TwoDA) or b""),
        tuple(dict.fromkeys(notes)), resource,
    )


@dataclass(frozen=True)
class AnimatedCamera:
    model: Any
    clip: Any
    fov: float
    height: float

    def at(self, seconds: float) -> Camera | None:
        pose = evaluate_aurora_animation_pose(self.model, self.clip, seconds)
        hook = pose.world_transforms_by_node.get("camerahook")
        if hook is None:
            return None
        eye = _add(hook.position, (0.0, 0.0, self.height))
        return Camera(eye, _add(eye, rotate_vector(hook.rotation, (0.0, 0.0, -1.0))),
                      rotate_vector(hook.rotation, (0.0, 1.0, 0.0)), self.fov)


def _cut_name(animation_id: int) -> str:
    return f"cut{animation_id - 1199:03d}"


def load_camera_model(scene: StageScene, name: str) -> Any:
    mdl = scene.resource(name, ResourceType.MDL)
    return load_kotor_model_from_bytes(mdl, scene.resource(name, ResourceType.MDX) or b"", resref=name) if mdl else None


def dialogue_models(dialogue: Dialogue) -> tuple[str, tuple[tuple[str, str], ...]]:
    root = _fields(dialogue.gff.root)
    stunts = []
    for item in root.get("StuntList", ()):
        fields = _fields(item)
        name = resref(fields.get("StuntModel"))
        if name:
            stunts.append((resref(fields.get("Participant")) or "owner", name))
    return resref(root.get("CameraModel")), tuple(stunts)


def load_stunt_actors(
    scene: StageScene, stunts: tuple[tuple[str, str], ...],
) -> tuple[tuple[StageActor, ...], tuple[str, ...]]:
    actors, notes = [], []
    for index, (participant, name) in enumerate(stunts):
        model = load_camera_model(scene, name)
        if model is None:
            notes.append(f"Stunt model {name} is unavailable.")
            continue
        if participant in {"player", "pc"}:
            player = next((actor for actor in scene.actors if actor.id == "stage:player"), None)
            player_model = player.attachment.source_model if player else None
            if player_model is None or not _matching_stunt_root(model, player_model):
                notes.append(f"Player stunt {name} is incompatible with the preview player rig.")
                continue
            # Player stunt MDLs can carry only the motion skeleton and partial head geometry.
            source = model
            model = copy(player_model)
            model.animations = list(source.animations)
            participant = "player"
            notes.append(f"Player stunt {name} uses the preview player's appearance.")
        if not any(node.vertices and node.faces and node.render for node in model.all_nodes()):
            notes.append(f"Stunt {name} has no renderable actor model.")
            continue
        actor = _actor(scene.model, model, AnimationEngine(model), f"stage:stunt:{index}:{name}", participant,
                       name, "", (0.0, 0.0, 0.0), 0.0, "", stunt=True)
        if actor:
            actors.append(actor)
    return tuple(actors), tuple(notes)


def _matching_stunt_root(source, target) -> bool:
    """Share a player stunt only when its placement and pelvis bind spaces match."""
    source_nodes = {node.name.casefold(): node for node in source.all_nodes()}
    target_nodes = {node.name.casefold(): node for node in target.all_nodes()
                    if not getattr(node, "_gr_bas_attachment_layer", False)}
    for name in ("cutscenedummy", "rootdummy", "pelvis_g"):
        old, new = source_nodes.get(name), target_nodes.get(name)
        if old is None or new is None:
            return False
        if name != "cutscenedummy":
            if old.parent is None or new.parent is None or old.parent.name.casefold() != new.parent.name.casefold():
                return False
        if hypot(*(a - b for a, b in zip(old.position, new.position))) > 0.005:
            return False
    return True


@dataclass(frozen=True)
class AnimationCue:
    name: str
    started: float
    length: float
    looping: bool
    fire_and_forget: bool
    clip: Any


@dataclass(frozen=True)
class CutsceneShot:
    node: Node
    start: float
    duration: float
    camera: Camera | None
    track: AnimatedCamera | None
    speaker: StageActor | None
    listener: StageActor | None
    cues: dict[str, AnimationCue]
    fade_type: int
    fade_delay: float
    fade_length: float
    fade_color: Vec3
    notes: tuple[str, ...]


@dataclass(frozen=True)
class CutsceneFrame:
    shot: CutsceneShot
    camera: Camera | None
    actors: tuple[ActorFrame, ...]
    fade: float
    sound: str
    time: float

    @property
    def line(self) -> str:
        return self.shot.node.text

    @property
    def speaker(self) -> StageActor | None:
        return self.shot.speaker

    @property
    def listener(self) -> StageActor | None:
        return self.shot.listener


class CutscenePlan:
    def __init__(self, shots: tuple[CutsceneShot, ...], actors: tuple[StageActor, ...]) -> None:
        self.shots = shots
        self.actors = actors
        self.starts = tuple(shot.start for shot in shots)
        self.duration = shots[-1].start + shots[-1].duration if shots else 0.0

    def frame(self, seconds: float, previous: float | None = None) -> CutsceneFrame | None:
        if not self.shots:
            return None
        seconds = min(self.duration, max(0.0, seconds))
        shot = self.shots[bisect_right(self.starts, seconds) - 1]
        local = seconds - shot.start
        camera = (shot.track.at(local) if shot.track else None) or shot.camera
        frames = []
        active_stunts = {actor.tag for actor in self.actors if actor.stunt and actor.id in shot.cues}
        for actor in self.actors:
            cue = shot.cues.get(actor.id)
            if (actor.stunt and cue is None) or (not actor.stunt and actor.tag in active_stunts):
                continue
            if cue and (not cue.fire_and_forget or cue.looping or seconds - cue.started <= cue.length):
                elapsed = seconds - cue.started
                time = elapsed % cue.length if cue.looping and cue.length else min(cue.length, elapsed)
                position = facing = None
                if actor.stunt:
                    evaluated = evaluate_aurora_animation_pose(actor.attachment.source_model, cue.clip, time)
                    anchor = evaluated.world_transforms_by_node.get("cutscenedummy")
                    if anchor:
                        position = anchor.position
                        forward = rotate_vector(anchor.rotation, (0.0, 1.0, 0.0))
                        facing = atan2(forward[1], forward[0])
                frames.append(ActorFrame(actor, cue.name, time, cue.looping, position, facing))
            else:
                frames.append(ActorFrame(actor, actor.idle, 0.0))
        fade_time = local - shot.fade_delay
        progress = max(0.0, min(1.0, fade_time / shot.fade_length)) if shot.fade_length else float(fade_time >= 0)
        fade = {1: 1.0 - progress, 2: progress, 3: 1.0}.get(shot.fade_type, 0.0)
        starts_line = previous is None or previous < shot.start <= seconds or previous > seconds
        sound = (shot.node.voice or shot.node.sound) if starts_line else ""
        return CutsceneFrame(shot, camera, tuple(frames), fade, sound, local)


def build_cutscene_plan(
    dialogue: Dialogue, route: Route, audio_seconds: dict[str, float], *,
    scene: StageScene | None = None, dialogue_name: str = "", camera_model: Any = None,
    added_cameras: dict[int, AuthoredCameraInstance] | None = None,
    stunt_actors: tuple[StageActor, ...] = (),
) -> CutscenePlan:
    actors = scene.actors if scene else ()
    player = next((actor for actor in actors if actor.id == "stage:player"), None)
    owners = [actor for actor in actors if dialogue_name and actor.conversation == dialogue_name]
    owner = owners[0] if len(owners) == 1 else None
    owner_note = ""
    if scene and not owners and dialogue_name[:3].isdigit() and scene.module.startswith(dialogue_name[:3]):
        candidates = [actor for actor in actors if dialogue_name[3:] in {actor.tag, actor.conversation}]
        if len(candidates) == 1:
            owner = candidates[0]
            owner_note = f"Preview treats {owner.tag} as the owner using the module-prefixed dialogue name."
    cameras = {**scene.cameras, **(added_cameras or {})} if scene else {}
    root = _fields(dialogue.gff.root)
    shots, start = [], 0.0
    retained: dict[str, AnimationCue] = {}

    def resolve(name: str, relative: StageActor | None, notes: list[str]) -> StageActor | None:
        if name in {"player", "pc"}:
            found = [player] if player else []
        elif name in {"owner", "conversation owner"}:
            found = [relative] if relative else []
        else:
            found = [actor for actor in actors if name in {actor.tag, actor.template} and name]
        if len(found) != 1:
            notes.append(f"{name or 'Participant'} has {'multiple placements' if found else 'no resolved placement'}.")
        return found[0] if len(found) == 1 else None

    for step in route.steps:
        node = step.node
        values = _fields(node.struct)
        notes = []
        camera = None
        track = None
        speaker = listener = None
        cues = {actor_id: cue for actor_id, cue in retained.items()
                if cue.fire_and_forget and (cue.looping or start - cue.started < cue.length)}
        if scene:
            speaker_name = resref(node.speaker)
            speaker = resolve(speaker_name, owner, notes)
            if speaker is owner and owner_note:
                notes.append(owner_note)
            listener_name = resref(values.get("Listener"))
            listener = resolve(listener_name, owner, notes) if listener_name else (owner if speaker is player else player)
            fov = values.get("CamFieldOfView", values.get("CameraFOV"))
            height = float(values.get("CamHeightOffset", 0.0))
            camera_id = values.get("CameraID", -1)
            angle = int(values.get("CameraAngle", 0))
            animation_id = int(values.get("CameraAnimation", -1))
            if 1200 <= animation_id < 10000:
                prefix = _cut_name(animation_id)
                tracks = [clip for clip in getattr(camera_model, "animations", ())
                          if clip.name.casefold() in {prefix, prefix + "w", prefix + "l"}]
                if len(tracks) == 1 and any(part.name.casefold() == "camerahook" for part in tracks[0].nodes):
                    track = AnimatedCamera(camera_model, tracks[0], _fov(fov), height)
                else:
                    notes.append(f"Camera animation {animation_id} has no unique camerahook track.")
            elif animation_id not in (-1, 0, 65535, 4294967295):
                notes.append(f"Camera animation {animation_id} is unsupported.")
            if angle == 6 and camera_id in cameras:
                placement = cameras[camera_id]
                camera = placed_camera(placement, fov, height)
                if any(abs(value) > 1e-4 for value in placement.orientation[1:3]):
                    notes.append(f"Camera {camera_id} has a non-retail orientation. Preview uses its yaw and Pitch.")
            elif angle == 6:
                notes.append(f"Camera {camera_id} is missing from the area GIT.")
            if not camera and not track:
                subject = speaker or listener
                if subject:
                    head = subject.head
                    other = listener if subject is speaker else speaker
                    if other and other is not subject and hypot(
                        other.head[0] - head[0], other.head[1] - head[1], other.head[2] - head[2]
                    ) <= 5:
                        other_head = other.head
                    else:
                        other_head = _add(head, _direction(degrees(subject.facing), 0, 1.2))
                        notes.append("Automatic framing uses the subject's facing when the other actor is absent or distant.")
                    # PIE expects feet and adds its own head height to the world-space look-at.
                    framed = solve_map_studio_pie_dialogue_camera(
                        speaker_position=_add(head, (0.0, 0.0, -1.25)),
                        listener_position=_add(other_head, (0.0, 0.0, -1.25)),
                        camera_angle=angle if 0 <= angle <= 4 else 0, camera_fov=fov,
                        camera_height_offset=height, target_height_offset=float(values.get("TarHeightOffset", 0.0)),
                    )
                    offset = _direction(framed.azimuth_deg, framed.elevation_deg, framed.distance)
                    camera = Camera(_add(framed.target, offset), framed.target, fov=framed.fov)
                    notes.append(f"Camera angle {angle} uses automatic preview framing.")
                else:
                    notes.append("Shot has no resolved camera or participant. Showing the module view.")

            for item in values.get("AnimList", ()):
                anim = _fields(item)
                participant = resref(anim.get("Participant")) or "owner"
                animation_id = int(anim.get("Animation", -1))
                tag = "player" if participant in {"player", "pc"} else participant
                replacements = [actor for actor in stunt_actors if actor.tag == tag]
                if len(replacements) == 1 and 1200 <= animation_id < 10000:
                    actor = replacements[0]
                    if participant in {"owner", speaker_name}:
                        speaker = actor
                else:
                    actor = listener if participant == "listener" else resolve(participant, owner or speaker, notes)
                if actor is None:
                    continue
                if animation_id >= 10000:
                    policy = scene.animations.get(animation_id - 10000)
                    candidates = (policy.name,) if policy and policy.name else ()
                else:
                    policy = scene.dialogue_animations.get(animation_id)
                    candidates = scene_animation_clip_candidates(animation_id)
                    if 1200 <= animation_id < 10000:
                        prefix = _cut_name(animation_id)
                        candidates = (prefix + "w", prefix + "l", prefix)
                    elif policy and policy.name:
                        candidates = (policy.name, *candidates)
                clip = next((clip for name in candidates if (clip := actor.engine._find_anim(name))), None)
                if clip is None:
                    notes.append(f"{participant}: animation {animation_id} is unavailable on {actor.attachment.source_model.name}.")
                    continue
                cues[actor.id] = AnimationCue(clip.name, start, clip.length, bool(policy and policy.looping),
                                               bool(policy and policy.fire_and_forget), clip)
                if policy and policy.overlay:
                    notes.append(f"{participant}: {clip.name} uses the base animation layer in preview.")
        raw_delay = values.get("Delay", -1)
        if raw_delay in (-1, 4294967295):
            raw_delay = root.get("DelayReply" if node.key.startswith("R") else "DelayEntry", 0)
        duration = map_studio_pie_dialogue_line_interval(
            node.text, delay_seconds=raw_delay if 0 <= raw_delay < 3600 else 0,
            audio_duration_seconds=audio_seconds.get(node.key),
        )
        if not node.text and not (node.voice or node.sound) and raw_delay == 0:
            duration = 0.2
        if track:
            duration = max(duration, float(track.clip.length))
        if values.get("WaitFlags"):
            notes.append("Wait flags use the preview timing policy.")
        if node.scripts:
            notes.append("Dialogue scripts are skipped during playback.")
        if node.voice and node.sound and node.voice != node.sound:
            notes.append(f"Secondary sound {node.sound} is omitted while voice plays.")
        fade_color = tuple(values.get("FadeColor", (0.0, 0.0, 0.0)))
        fade_type = int(values.get("FadeType", 0))
        if fade_type not in (0, 1, 2, 3):
            notes.append(f"Fade type {fade_type} is unsupported.")
        shots.append(CutsceneShot(
            node, start, duration, camera, track, speaker, listener, cues, fade_type,
            max(0.0, float(values.get("FadeDelay", 0.0))), max(0.0, float(values.get("FadeLength", 0.0))),
            fade_color, tuple(dict.fromkeys(notes)),
        ))
        retained = cues
        start += duration
    return CutscenePlan(tuple(shots), actors + stunt_actors)


def camera_bundle(git: GFF, dialogue: Dialogue, area: str, name: str) -> bytes:
    """Keep the two loose resources in one atomic Save a copy output."""
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile

    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr(f"{name}.dlg", dialogue.to_bytes())
        archive.writestr(f"{area}.git", bytes_gff(git))
    return output.getvalue()
