"""Build the Pico Stretch 2 studio scene in Blender from the KiCad GLB export.

Run through render.sh, or directly:

  blender -b --python scripts/flyby/build_scene.py -- \
      --glb board.glb --out outdir [--frames 60,200 | --range 1 300]

It builds the scene, bakes the camera move and highlight animation, writes
outdir/flyby.json (callout tracks for overlay.py) and outdir/flyby.blend, and
renders the requested frames to outdir/frames/NNNN.png.

The GLB comes from `kicad-cli pcb export glb` of pico-stretch2.kicad_pcb with
tracks, pads, zones, silkscreen and soldermask, so every trace, pad and legend
in the render is the real board.

Scene units are millimetres. Board frame: origin at the board centre, +X toward
the radio end, -X toward USB-C, +Z up, z = 0 at the bottom face.
"""

import argparse
import json
import math
import os
import sys

import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Matrix, Vector

# --------------------------------------------------------------------------
# Constants

BOARD_CX_MM = 150.2  # KiCad x of the board centre
BOARD_CY_MM = 101.5  # KiCad y of the board centre
BOARD_T = 1.6
RELIEF = 0.064  # how far copper is lifted so it stands ~0.035 mm proud of the mask

ACCENT = (1.0, 0.36, 0.08)  # linear RGB of the highlight orange (~#FF9F4A lit)
ENV = 0.22  # world light strength
BG = 0.0065  # linear grey of the backdrop (#141414, Kelvin's canvas)

# Castellated row: pad n (0..31) sits at x = PAD_X0 + n * 2.54
PAD_X0 = 110.8 - BOARD_CX_MM
PAD_PITCH = 2.54


def kxy(kx, ky):
    """KiCad board mm -> board-frame mm."""
    return (kx - BOARD_CX_MM, BOARD_CY_MM - ky)


# --------------------------------------------------------------------------
# Import and layers


def import_board(glb):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.gltf(filepath=glb)
    scene = bpy.context.scene
    scene.unit_settings.system = "METRIC"
    scene.unit_settings.scale_length = 0.001  # 1 unit = 1 mm (gives real macro DOF)

    rig = bpy.data.objects.new("Rig", None)
    board = bpy.data.objects.new("Board", None)
    scene.collection.objects.link(rig)
    scene.collection.objects.link(board)
    board.parent = rig
    board.scale = (1000, 1000, 1000)
    board.location = (-BOARD_CX_MM, BOARD_CY_MM, 0)
    for o in list(scene.objects):
        if o.parent is None and o not in (rig, board):
            o.parent = board
    bpy.context.view_layer.update()
    return scene, rig


def classify_layers():
    """Find the board layer meshes KiCad wrote and name them."""
    layers = {}
    for o in bpy.data.objects:
        if o.type != "MESH":
            continue
        n = o.data.name.lower()
        zs = [(o.matrix_world @ Vector(c)).z for c in o.bound_box]
        top = max(zs) > BOARD_T * 0.9 and min(zs) > BOARD_T * 0.5
        key = None
        if "_copper" in n:
            key = "copper"
        elif "_pad" in n:
            key = "pads"
        elif "_via" in n:
            key = "vias"
        elif "_silkscreen" in n:
            key = "silk_top" if top else "silk_bot"
        elif "_soldermask" in n:
            key = "mask_top" if top else "mask_bot"
        elif "_pcb" in n:
            key = "body"
        if key:
            layers[key] = o
            o.name = "L_" + key
    missing = {"copper", "pads", "vias", "silk_top", "silk_bot", "mask_top", "mask_bot", "body"} - set(layers)
    if missing:
        raise RuntimeError(f"board layers not found in GLB: {sorted(missing)}")
    return layers


# --------------------------------------------------------------------------
# Materials


def principled(name, color, metallic=0.0, rough=0.5, alpha=1.0, emission=None, strength=0.0, coat=0.0):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    b = next(n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    b.inputs["Base Color"].default_value = (*color, 1)
    b.inputs["Metallic"].default_value = metallic
    b.inputs["Roughness"].default_value = rough
    b.inputs["Alpha"].default_value = alpha
    if coat:
        b.inputs["Coat Weight"].default_value = coat
        b.inputs["Coat Roughness"].default_value = 0.15
    if emission:
        b.inputs["Emission Color"].default_value = (*emission, 1)
        b.inputs["Emission Strength"].default_value = strength
    return m


def set_material(o, m):
    o.data.materials.clear()
    o.data.materials.append(m)


def raise_outer_faces(o, dz):
    """Lift the outer copper faces dz mm through the mask plane (both sides)."""
    m = o.matrix_world
    mi = m.inverted()
    for v in o.data.vertices:
        w = m @ v.co
        if w.z > 1.55:
            w.z += dz
        elif w.z < -0.03:
            w.z -= dz
        else:
            continue
        v.co = mi @ w
    o.data.update()


def board_materials(layers):
    mask = principled("Soldermask", (0.02, 0.125, 0.05), rough=0.22, coat=0.6)
    copper = principled("Copper", (0.95, 0.80, 0.55), metallic=1.0, rough=0.45)
    enig = principled("ENIG", (1.0, 0.86, 0.56), metallic=1.0, rough=0.42)
    silk = principled("Silkscreen", (0.86, 0.86, 0.84), rough=0.6)
    body = principled("FR4", (0.03, 0.06, 0.035), rough=0.6)
    set_material(layers["mask_top"], mask)
    set_material(layers["mask_bot"], mask)
    # Mask-covered copper: tracks, pours and tented vias stand proud of the bare
    # laminate, as on a real board, so their edges catch the light.
    covered = principled("MaskOverCopper", (0.034, 0.185, 0.07), rough=0.22, coat=0.6)
    set_material(layers["copper"], covered)
    set_material(layers["vias"], covered)
    set_material(layers["pads"], enig)
    set_material(layers["silk_top"], silk)
    set_material(layers["silk_bot"], silk)
    set_material(layers["body"], body)
    # KiCad stacks mask and silk 10-25 um above copper; widen that a little so
    # the rasteriser never z-fights at flyby distances.
    s = 1 / 1000  # layer objects live in the metre-scaled Board frame
    layers["mask_top"].location.z += 0.012 * s
    layers["silk_top"].location.z += 0.06 * s
    layers["mask_bot"].location.z -= 0.012 * s
    layers["silk_bot"].location.z -= 0.06 * s
    for key in ("copper", "vias", "pads"):
        raise_outer_faces(layers[key], RELIEF)


def tune_component_materials(skip):
    """The STEP-derived materials are flat colours; give them real surfaces."""
    for m in bpy.data.materials:
        if m in skip or not m.use_nodes:
            continue
        b = next((n for n in m.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
        if b is None:
            continue
        r, g, bl = b.inputs["Base Color"].default_value[:3]
        mx, mn = max(r, g, bl), min(r, g, bl)
        sat = (mx - mn) / mx if mx > 0 else 0
        if mx < 0.15:  # black plastic / epoxy
            b.inputs["Base Color"].default_value = (max(r * 2.2, 0.03), max(g * 2.2, 0.03), max(bl * 2.2, 0.032), 1)
            b.inputs["Roughness"].default_value = 0.52
        elif sat < 0.2 and mx < 0.85:  # tin, steel, nickel
            k = 0.82 / mx
            b.inputs["Base Color"].default_value = (r * k, g * k, bl * k, 1)
            b.inputs["Metallic"].default_value = 1.0
            b.inputs["Roughness"].default_value = 0.32
        elif sat < 0.82 and r >= g >= bl and mx > 0.4:  # gold / brass
            b.inputs["Metallic"].default_value = 1.0
            b.inputs["Roughness"].default_value = 0.34
        elif g > 2 * r and g > 2 * bl:  # the radio module's own PCB
            b.inputs["Base Color"].default_value = (0.12, 0.40, 0.15, 1)
            b.inputs["Roughness"].default_value = 0.5
        else:
            b.inputs["Roughness"].default_value = 0.5


# --------------------------------------------------------------------------
# Studio


def build_world(scene):
    w = bpy.data.worlds.new("Studio")
    scene.world = w
    w.use_nodes = True
    nt = w.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputWorld")
    mix = nt.nodes.new("ShaderNodeMixShader")
    lp = nt.nodes.new("ShaderNodeLightPath")
    cam_bg = nt.nodes.new("ShaderNodeBackground")
    cam_bg.inputs["Color"].default_value = (BG, BG, BG, 1)
    env = nt.nodes.new("ShaderNodeBackground")
    env.name = "Env"
    env.inputs["Strength"].default_value = ENV
    tc = nt.nodes.new("ShaderNodeTexCoord")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].position = 0.35
    ramp.color_ramp.elements[0].color = (0.01, 0.01, 0.012, 1)
    ramp.color_ramp.elements[1].position = 0.95
    ramp.color_ramp.elements[1].color = (1, 1, 1, 1)
    mp = nt.nodes.new("ShaderNodeMapRange")
    mp.inputs["From Min"].default_value = -1
    mp.inputs["From Max"].default_value = 1
    nt.links.new(tc.outputs["Generated"], sep.inputs[0])
    nt.links.new(sep.outputs["Z"], mp.inputs["Value"])
    nt.links.new(mp.outputs["Result"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], env.inputs["Color"])
    nt.links.new(lp.outputs["Is Camera Ray"], mix.inputs["Fac"])
    nt.links.new(env.outputs[0], mix.inputs[1])
    nt.links.new(cam_bg.outputs[0], mix.inputs[2])
    nt.links.new(mix.outputs[0], out.inputs["Surface"])
    return w


def area_light(scene, name, loc, size, power, color=(1, 1, 1), aim=(0, 0, 0)):
    d = bpy.data.lights.new(name, "AREA")
    d.shape = "DISK"
    d.size = size
    d.energy = power
    d.color = color
    if hasattr(d, "use_shadow_jitter"):
        d.use_shadow_jitter = True
    o = bpy.data.objects.new(name, d)
    o.location = loc
    scene.collection.objects.link(o)
    o.rotation_euler = (Vector(aim) - Vector(loc)).to_track_quat("-Z", "Y").to_euler()
    return o


def build_studio(scene, floor_z):
    build_world(scene)
    bpy.ops.mesh.primitive_plane_add(size=6000, location=(0, 0, floor_z))
    floor = bpy.context.object
    floor.name = "Floor"
    set_material(floor, principled("Floor", (0.012, 0.012, 0.013), rough=0.7))
    lights = [
        area_light(scene, "Key", (197, 138, 260), 220, 7.0e5, (1.0, 0.97, 0.93)),
        area_light(scene, "Fill", (-240, -120, 180), 300, 2.0e5, (0.92, 0.96, 1.0)),
        area_light(scene, "Rim", (160, -220, 120), 160, 3.5e5, (1.0, 1.0, 1.0)),
        area_light(scene, "Top", (0, 0, 380), 300, 2.0e5),
    ]
    return lights


# --------------------------------------------------------------------------
# Highlights


def emission_material(name, color, strength):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    e = nt.nodes.new("ShaderNodeEmission")
    e.inputs["Color"].default_value = (*color, 1)
    e.inputs["Strength"].default_value = strength
    nt.links.new(e.outputs[0], out.inputs["Surface"])
    return m


def rounded_rect_points(w, h, r, seg=8):
    r = min(r, w / 2, h / 2)
    pts = []
    for cx, cy, a0 in ((w / 2 - r, h / 2 - r, 0), (-w / 2 + r, h / 2 - r, 90), (-w / 2 + r, -h / 2 + r, 180), (w / 2 - r, -h / 2 + r, 270)):
        for i in range(seg + 1):
            a = math.radians(a0 + 90 * i / seg)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def glow_frame(scene, rig, name, cx, cy, w, h, z, mat, r=0.7, thick=0.07):
    cu = bpy.data.curves.new(name, "CURVE")
    cu.dimensions = "3D"
    cu.bevel_depth = thick
    cu.bevel_resolution = 3
    cu.fill_mode = "FULL"
    sp = cu.splines.new("POLY")
    pts = rounded_rect_points(w, h, r)
    sp.points.add(len(pts) - 1)
    for p, (x, y) in zip(sp.points, pts):
        p.co = (x, y, 0, 1)
    sp.use_cyclic_u = True
    cu.materials.append(mat)
    o = bpy.data.objects.new(name, cu)
    o.location = (cx, cy, z)
    o.parent = rig
    o.visible_shadow = False
    scene.collection.objects.link(o)
    return o


def part_bounds(ref):
    o = bpy.data.objects[ref]
    pts = [o.matrix_world @ Vector(c) for c in o.bound_box]
    lo = Vector((min(p[i] for p in pts) for i in range(3)))
    hi = Vector((max(p[i] for p in pts) for i in range(3)))
    return lo, hi


def frame_around(scene, rig, name, refs, mat, margin=0.45, z=None, **kw):
    los, his = zip(*(part_bounds(r) for r in refs))
    lo = Vector((min(v[i] for v in los) for i in range(3)))
    hi = Vector((max(v[i] for v in his) for i in range(3)))
    c = (lo + hi) / 2
    return glow_frame(scene, rig, name, c.x, c.y, hi.x - lo.x + 2 * margin, hi.y - lo.y + 2 * margin, BOARD_T + 0.12 if z is None else z, mat, **kw)


# --------------------------------------------------------------------------
# Camera


def build_camera(scene):
    cd = bpy.data.cameras.new("Cam")
    cd.sensor_width = 36
    cd.clip_start = 2
    cd.clip_end = 5000
    cam = bpy.data.objects.new("Cam", cd)
    tgt = bpy.data.objects.new("CamTarget", None)
    scene.collection.objects.link(cam)
    scene.collection.objects.link(tgt)
    c = cam.constraints.new("TRACK_TO")
    c.target = tgt
    c.track_axis = "TRACK_NEGATIVE_Z"
    c.up_axis = "UP_Y"
    cd.dof.use_dof = True
    cd.dof.focus_object = tgt
    scene.camera = cam
    return cam, tgt


def pose_camera(cam, tgt, target, dist, az, el, lens=70, fstop=11, shift=(0, 0)):
    a, e = math.radians(az), math.radians(el)
    tgt.location = target
    cam.location = Vector(target) + dist * Vector((math.cos(e) * math.cos(a), math.cos(e) * math.sin(a), math.sin(e)))
    cam.data.lens = lens
    cam.data.dof.aperture_fstop = fstop
    cam.data.shift_x, cam.data.shift_y = shift


# --------------------------------------------------------------------------
# Render settings


def setup_render(scene, engine, res, samples):
    scene.render.resolution_x, scene.render.resolution_y = res
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.film_transparent = False
    if engine == "CYCLES":
        scene.render.engine = "CYCLES"
        prefs = bpy.context.preferences.addons["cycles"].preferences
        prefs.compute_device_type = "METAL"
        prefs.get_devices()
        for d in prefs.devices:
            d.use = d.type == "METAL"
        scene.cycles.device = "GPU"
        scene.cycles.samples = samples
        scene.cycles.use_adaptive_sampling = True
        scene.cycles.use_denoising = True
        scene.cycles.max_bounces = 8
        scene.cycles.transparent_max_bounces = 8
    else:
        scene.render.engine = "BLENDER_EEVEE"
        ee = scene.eevee
        ee.taa_render_samples = samples
        ee.use_shadows = True
        ee.shadow_ray_count = 3
        ee.shadow_step_count = 8
        ee.use_raytracing = True
        ee.ray_tracing_method = "SCREEN"
        ee.ray_tracing_options.resolution_scale = "1"
        ee.fast_gi_ray_count = 4
    vs = scene.view_settings
    vs.view_transform = "AgX"
    for look in ("AgX - Medium High Contrast", "Medium High Contrast"):
        try:
            vs.look = look
            break
        except TypeError:
            pass
    vs.exposure = 0.35


def setup_bloom(scene):
    """Glare on the emissive highlight frames. Returns False if unavailable."""
    try:
        tree = bpy.data.node_groups.new("FlybyComp", "CompositorNodeTree")
        scene.compositing_node_group = tree
        tree.interface.new_socket("Image", in_out="OUTPUT", socket_type="NodeSocketColor")
        rl = tree.nodes.new("CompositorNodeRLayers")
        gl = tree.nodes.new("CompositorNodeGlare")
        out = tree.nodes.new("NodeGroupOutput")
        for key, val in (("Type", "Bloom"), ("Quality", "High")):
            if key in gl.inputs:
                gl.inputs[key].default_value = val
        for key, val in (("Threshold", 3.0), ("Strength", 0.55), ("Size", 0.35), ("Saturation", 1.0)):
            if key in gl.inputs:
                gl.inputs[key].default_value = val
        tree.links.new(rl.outputs["Image"], gl.inputs["Image"])
        tree.links.new(gl.outputs["Image"], out.inputs[0])
        return True
    except Exception as e:  # noqa: BLE001 - bloom is optional polish
        print("BLOOM unavailable:", e)
        return False


# --------------------------------------------------------------------------
# Animation

FPS = 30
LENS = 70
LIFT = 9.0  # mm the board rises mid-flip so it clears the floor
PARAMS = ["tx", "ty", "tz", "dist", "az", "el", "px", "py", "fstop", "flip", "dim"]


def pose(target, dist, az, el, at=(0.5, 0.5), fstop=8.0, flip=0.0, dim=1.0):
    """Camera orbiting `target`; `at` is where the target lands on screen."""
    return dict(tx=target[0], ty=target[1], tz=target[2], dist=dist, az=az, el=el, px=at[0], py=at[1], fstop=fstop, flip=flip, dim=dim)


def smoother(x):
    return x * x * x * (x * (6 * x - 15) + 10)


def bake(shots, n):
    """Per-frame parameter table: linear drift inside a shot, eased whip between
    shots, then a short gaussian so velocity never steps."""
    import numpy as np

    keys = []
    for s in shots:
        a = s["a"]
        b = dict(a, **s.get("b", {}))
        keys.append((s["t0"], [a[k] for k in PARAMS], True))
        keys.append((s["t1"], [b[k] for k in PARAMS], False))
    arr = np.zeros((n, len(PARAMS)))
    j = 0
    for f in range(n):
        t = f / FPS
        while j < len(keys) - 2 and t >= keys[j + 1][0]:
            j += 1
        t0, v0, _ = keys[j]
        t1, v1, ease = keys[j + 1]
        u = min(max((t - t0) / (t1 - t0), 0.0), 1.0)
        if ease:
            u = smoother(u)
        arr[f] = [(1 - u) * x + u * y for x, y in zip(v0, v1)]
    k = np.exp(-0.5 * (np.arange(-8, 9) / 2.5) ** 2)
    k /= k.sum()
    pad = np.pad(arr, ((8, 8), (0, 0)), mode="edge")
    return np.stack([np.convolve(pad[:, i], k, mode="valid") for i in range(len(PARAMS))], axis=1).tolist()


def cam_state(row, aspect):
    tx, ty, tz, dist, az, el, px, py = row[:8]
    a, e = math.radians(az), math.radians(el)
    tgt = Vector((tx, ty, tz))
    pos = tgt + dist * Vector((math.cos(e) * math.cos(a), math.cos(e) * math.sin(a), math.sin(e)))
    return tgt, pos, (0.5 - px, (py - 0.5) / aspect)


def rig_matrix(flip):
    """Board flipped `flip` degrees about its long axis through mid-thickness."""
    th = math.radians(flip)
    h = BOARD_T / 2
    return Matrix.Translation((0, h * math.sin(th), h - h * math.cos(th) + LIFT * math.sin(th))) @ Matrix.Rotation(th, 4, "X")


def project(row, p, aspect):
    """World point -> screen fraction (origin top-left), matching the baked camera."""
    tgt, pos, (shx, shy) = cam_state(row, aspect)
    f = (tgt - pos).normalized()
    r = f.cross(Vector((0, 0, 1))).normalized()
    u = r.cross(f)
    d = Vector(p) - pos
    zc = d.dot(f)
    k = LENS / 36
    return [0.5 + k * d.dot(r) / zc - shx, 0.5 - (k * d.dot(u) / zc - shy) * aspect]


def key_highlight(o, t_in, t_out):
    """Stroke draws on at t_in and wipes off by t_out."""
    cu = o.data
    cu.bevel_factor_mapping_start = cu.bevel_factor_mapping_end = "SPLINE"
    fi, fo = round(t_in * FPS) + 1, round(t_out * FPS) + 1
    for prop, frame, val in (
        ("bevel_factor_end", fi, 0.0),
        ("bevel_factor_end", fi + int(0.55 * FPS), 1.0),
        ("bevel_factor_start", fo - int(0.35 * FPS), 0.0),
        ("bevel_factor_start", fo, 1.0),
    ):
        setattr(cu, prop, val)
        cu.keyframe_insert(prop, frame=frame)
    for frame, hidden in ((1, True), (fi, False), (fo, True)):
        o.hide_render = hidden
        o.keyframe_insert("hide_render", frame=frame)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--glb", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--engine", default="EEVEE")
    ap.add_argument("--samples", type=int, default=0)
    ap.add_argument("--frames", default="", help="comma-separated frames to render as previews")
    ap.add_argument("--range", nargs=2, type=int, help="first and last frame to render")
    ap.add_argument("--res", default="1920x1080")
    ap.add_argument("--no-save", action="store_true", help="skip writing flyby.json / flyby.blend")
    a = ap.parse_args(sys.argv[sys.argv.index("--") + 1 :])
    res = tuple(int(v) for v in a.res.split("x"))
    aspect = res[0] / res[1]
    samples = a.samples or (128 if a.engine == "CYCLES" else 40)
    os.makedirs(os.path.join(a.out, "frames"), exist_ok=True)

    scene, rig = import_board(a.glb)
    layers = classify_layers()
    before = set(bpy.data.materials)
    board_materials(layers)
    tune_component_materials(set(bpy.data.materials) - before)
    lights = build_studio(scene, floor_z=-7)
    cam, tgt = build_camera(scene)
    cam.data.lens = LENS
    setup_render(scene, a.engine, res, samples)
    setup_bloom(scene)
    scene.render.fps = FPS
    scene.render.use_motion_blur = True
    scene.render.motion_blur_shutter = 0.4
    bpy.data.objects["J2"].hide_render = True  # the SWD header is left unfitted
    bpy.context.view_layer.update()

    glow = emission_material("Glow", ACCENT, 28)
    glow_w = emission_material("GlowWhite", (0.8, 0.9, 1.0), 14)

    def top(ref):
        lo, hi = part_bounds(ref)
        return ((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, hi.z)

    usb, u4, u6, u5 = top("USB1"), top("U4"), top("U6"), top("U5")
    edge = PAD_PITCH / 2
    x0, x1, x2 = PAD_X0 - edge, PAD_X0 + 19 * PAD_PITCH + edge, PAD_X0 + 31 * PAD_PITCH + edge
    zb = -0.17  # just under the bottom face
    jp1, jp4, jp2, jp3 = kxy(111.6, 107.8), kxy(127.6, 96.4), kxy(169.7, 106.675), kxy(163.35, 106.75)

    F = dict(
        usb=frame_around(scene, rig, "HL_usb", ["USB1"], glow, margin=0.5),
        flash=frame_around(scene, rig, "HL_flash", ["U4"], glow, margin=0.5),
        psram=frame_around(scene, rig, "HL_psram", ["U6"], glow, margin=0.5),
        pico=glow_frame(scene, rig, "HL_pico", (x0 + x1) / 2, 0, x1 - x0 - 0.3, 21.6, BOARD_T + 0.15, glow_w, r=1.0, thick=0.09),
        stretch=glow_frame(scene, rig, "HL_stretch", (x1 + x2) / 2, 0, x2 - x1 - 0.3, 21.6, BOARD_T + 0.15, glow, r=1.0, thick=0.09),
        radio=frame_around(scene, rig, "HL_radio", ["U5"], glow, margin=0.5, z=BOARD_T + 0.14),
        jp1=glow_frame(scene, rig, "HL_jp1", jp1[0], jp1[1], 3.8, 2.7, zb, glow, r=0.6, thick=0.06),
        jp4=glow_frame(scene, rig, "HL_jp4", jp4[0], jp4[1], 3.8, 2.7, zb, glow, r=0.6, thick=0.06),
        jp23=glow_frame(scene, rig, "HL_jp23", (jp2[0] + jp3[0]) / 2, (jp2[1] + jp3[1]) / 2, abs(jp2[0] - jp3[0]) + 3.8, 2.8, zb, glow, r=0.6, thick=0.06),
    )

    # World-space point of a back-side feature once the board is flipped.
    def back(p):
        return (p[0], -p[1], BOARD_T + 0.05)

    hero = pose((2, 0, 1), 250, 125, 52, fstop=16)
    dimmed = 0.82
    shots = [
        dict(t0=0.0, t1=0.1, a=pose((-20, 0, 1.5), 120, 96, 16, fstop=11)),
        dict(t0=1.7, t1=4.1, a=hero, b=dict(az=131, dist=244)),
        dict(t0=5.0, t1=7.8, a=pose((usb[0] + 4, usb[1], 2.2), 62, 214, 20, at=(0.58, 0.535), fstop=4.5, dim=dimmed), b=dict(az=206, el=22)),
        dict(t0=8.7, t1=11.4, a=pose((u4[0], u4[1], 2.6), 60, 262, 24, at=(0.5, 0.66), fstop=4.5, dim=dimmed), b=dict(az=252, el=26)),
        dict(t0=12.4, t1=15.1, a=pose((u6[0], u6[1], 2.4), 60, 98, 24, at=(0.5, 0.66), fstop=4.5, dim=dimmed), b=dict(az=108, el=26)),
        dict(t0=16.3, t1=22.4, a=pose((0, 0, 0.8), 262, 273, 55, at=(0.5, 0.6), fstop=16), b=dict(az=267, dist=250)),
        dict(t0=23.3, t1=26.0, a=pose((u5[0] - 3, 0, 2.5), 70, 285, 24, at=(0.55, 0.66), fstop=4.5, dim=dimmed), b=dict(az=295, el=26)),
        dict(t0=28.2, t1=31.2, a=pose((-30, 0.5, 1.6), 105, 450, 48, at=(0.5, 0.6), fstop=8, flip=180, dim=dimmed), b=dict(az=458, dist=98)),
        dict(t0=32.0, t1=34.8, a=pose((16.3, 4.5, 1.6), 84, 450, 30, at=(0.5, 0.72), fstop=5.6, flip=180, dim=dimmed), b=dict(az=441, dist=80)),
        dict(t0=36.6, t1=40.0, a=dict(hero, az=479), b=dict(az=487, dist=244)),
    ]
    total = shots[-1]["t1"]
    n = round(total * FPS)
    arr = bake(shots, n)

    callouts = [
        dict(title="USB-C", sub="USB 2.0  ·  ESD-protected data lines", t=(5.0, 7.9), at=[usb], label=(0.385, 0.215), dir=-1),
        dict(title="16 MB FLASH", sub="W25Q128JV  ·  QSPI", t=(8.7, 11.5), at=[u4], label=(0.60, 0.2), dir=1),
        dict(title="PSRAM", sub="Optional  ·  8–16 MB", t=(12.4, 15.2), at=[u6], label=(0.40, 0.2), dir=-1),
        dict(title="CLASSIC 40-PIN LAYOUT", sub="Drop-in Pico / Pico 2 footprint", t=(16.5, 22.5), at=[(x0 + 7, 10.8, BOARD_T)], label=(0.25, 0.2), dir=1),
        dict(title="THE STRETCH", sub="+24 pads  ·  every GPIO exposed", t=(18.9, 22.5), at=[(x1 + 4, 10.8, BOARD_T)], label=(0.66, 0.2), dir=1),
        dict(title="RADIO MODULE 2", sub="Optional  ·  Wi-Fi + Bluetooth", t=(23.3, 26.1), at=[u5], label=(0.42, 0.2), dir=-1),
        dict(title="PSRAM CHIP SELECT", sub="Solder jumper  ·  GPIO0 or GPIO47", t=(28.2, 31.3), at=[(jp4[0], jp4[1], zb), (jp1[0], jp1[1], zb)], label=(0.56, 0.2), dir=1),
        dict(title="RADIO ENABLE", sub="Close both jumpers to connect the RM2", t=(32.0, 34.9), at=[((jp2[0] + jp3[0]) / 2, jp2[1], zb)], label=(0.58, 0.2), dir=1),
    ]
    highlights = [
        ("usb", 5.0, 7.9),
        ("flash", 8.7, 11.5),
        ("psram", 12.4, 15.2),
        ("pico", 16.5, 22.5),
        ("stretch", 18.9, 22.5),
        ("radio", 23.3, 26.1),
        ("jp4", 28.2, 31.3),
        ("jp1", 28.5, 31.3),
        ("jp23", 32.0, 34.9),
    ]

    # ---- bake keys
    scene.frame_start, scene.frame_end = 1, n
    base = [(l.data, l.data.energy) for l in lights]
    env = scene.world.node_tree.nodes["Env"].inputs["Strength"]
    rig.rotation_mode = "XYZ"
    for f in range(n):
        row = arr[f]
        t_, pos, (shx, shy) = cam_state(row, aspect)
        fr = f + 1
        cam.location, tgt.location = pos, t_
        cam.keyframe_insert("location", frame=fr)
        tgt.keyframe_insert("location", frame=fr)
        cd = cam.data
        cd.shift_x, cd.shift_y, cd.dof.aperture_fstop = shx, shy, row[8]
        cd.keyframe_insert("shift_x", frame=fr)
        cd.keyframe_insert("shift_y", frame=fr)
        cd.dof.keyframe_insert("aperture_fstop", frame=fr)
        m = rig_matrix(row[9])
        rig.location = m.to_translation()
        rig.rotation_euler = (math.radians(row[9]), 0, 0)
        rig.keyframe_insert("location", frame=fr)
        rig.keyframe_insert("rotation_euler", frame=fr)
        for d, e in base:
            d.energy = e * row[10]
            d.keyframe_insert("energy", frame=fr)
        env.default_value = ENV * row[10]
        env.keyframe_insert("default_value", frame=fr)
    for name, t_in, t_out in highlights:
        key_highlight(F[name], t_in, t_out)

    # ---- callout tracks for the overlay
    meta = dict(fps=FPS, frames=n, callouts=[], titles=[dict(kind="title", t=(0.9, 4.2)), dict(kind="end", t=(37.0, total + 1))])
    for c in callouts:
        f0, f1 = round(c["t"][0] * FPS), min(round(c["t"][1] * FPS), n - 1)
        tracks = [[project(arr[f], rig_matrix(arr[f][9]) @ Vector(p), aspect) for f in range(f0, f1 + 1)] for p in c["at"]]
        meta["callouts"].append(dict(title=c["title"], sub=c["sub"], f0=f0, f1=f1, label=c["label"], dir=c["dir"], tracks=tracks))
    if not a.no_save:
        with open(os.path.join(a.out, "flyby.json"), "w") as fh:
            json.dump(meta, fh)
        bpy.ops.wm.save_as_mainfile(filepath=os.path.join(a.out, "flyby.blend"))

    # ---- render
    if a.frames:
        for fr in (int(v) for v in a.frames.split(",")):
            scene.frame_set(fr)
            scene.render.filepath = os.path.join(a.out, "preview", f"{fr:04d}.png")
            bpy.ops.render.render(write_still=True)
    if a.range:
        scene.frame_start, scene.frame_end = a.range
        scene.render.filepath = os.path.join(a.out, "frames", "")
        bpy.ops.render.render(animation=True)


main()
