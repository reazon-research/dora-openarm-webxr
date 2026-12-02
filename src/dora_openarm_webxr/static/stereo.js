// Copyright 2026 Enactic, Inc.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Draws the head camera as a stereo panel inside the WebXR session.
// Selected with "view: stereo" in the view configuration, and meant to
// be paired with "panel: lock: head" there.
//
// The panel is locked to the operator's head. The camera sits on a neck
// that follows them, so the image already lags; keeping the frame
// steady makes that lag far easier to tolerate than a whole view that
// slides late.
//
// The camera sees less than the headset shows, so the panel covers the
// field of view it is given and leaves the rest of the display empty.
// Giving it more than the camera really sees fills more of the view but
// magnifies. All of these numbers come from the node, which pushes them
// over the "control" data channel when the connection opens.
//
// With a rectification ("stereo: rectify_file" in the view configuration:
// the lens model and each eye's rotation, from the bench's stereo_calib.py)
// the page can also straighten the raw fisheye images itself, per pixel:
// for every pixel of the display it works out the direction it looks in,
// turns that into the camera's frame and looks up where the lens put that
// direction in the image. "stereo: modes" lists the views to cycle through
// with Y on the left controller:
//
//   raw          the image as it is, on the flat panel described above
//   straight     straightened and life-size, locked to the head
//   look_around  straightened and life-size, fixed in the room facing
//                where the head faced when it was picked, so turning the
//                head shows the rest of a wide lens's view
//
// "stereo: views" instead lists views that can each come from a different
// camera pair: every entry has a mode, a name for the label, its own
// rectify_file (and camera FOV for raw), and a "pair" the page reports to
// the node every frame (the camera_pair output), so a switch node can send
// that pair's images. A label names the view for a moment after a switch.

import { createVideoSource } from "./video-source.js";

const VERTEX_SHADER = `
attribute vec2 a_corner;
uniform mat4 u_projection;
uniform vec2 u_half_extent;
uniform vec2 u_center;
uniform float u_distance;
uniform vec2 u_uv_offset;
varying vec2 v_uv;
void main() {
  gl_Position =
    u_projection *
    vec4(a_corner * u_half_extent + u_center, -u_distance, 1.0);
  // Flipped because the image starts at its top row and texture
  // coordinates start at the bottom. Done here rather than with
  // UNPACK_FLIP_Y_WEBGL, which browsers honour inconsistently.
  v_uv = vec2((a_corner.x + 1.0) * 0.5, (1.0 - a_corner.y) * 0.5) +
    u_uv_offset;
}
`;

const FRAGMENT_SHADER = `
precision mediump float;
uniform sampler2D u_texture;
varying vec2 v_uv;
void main() {
  if (v_uv.x < 0.0 || v_uv.x > 1.0 || v_uv.y < 0.0 || v_uv.y > 1.0) {
    discard;
  }
  gl_FragColor = texture2D(u_texture, v_uv);
}
`;

// Full-viewport pass for the straightened views: every fragment computes
// its own view direction from the projection, so nothing about the panel's
// size or distance matters.
const LENS_VERTEX_SHADER = `
attribute vec2 a_corner;
varying vec2 v_ndc;
void main() {
  gl_Position = vec4(a_corner, 0.0, 1.0);
  v_ndc = a_corner;
}
`;

// Kannala-Brandt fisheye model, as OpenCV's cv2.fisheye: a direction at
// angle theta from the axis lands at f * theta * (1 + k1 theta^2 + ...)
// pixels from the image center.
const LENS_FRAGMENT_SHADER = `
precision highp float;
uniform sampler2D u_texture;
// Column-major projection terms: x_ndc = (P0 x + P8 z) / -z, likewise y.
uniform vec4 u_projection_terms;
uniform mat3 u_to_camera;
uniform vec4 u_lens;
uniform vec4 u_distortion;
uniform vec2 u_image_size;
uniform float u_max_theta;
varying vec2 v_ndc;
void main() {
  vec3 ray = vec3(
    (v_ndc.x + u_projection_terms.z) / u_projection_terms.x,
    (v_ndc.y + u_projection_terms.w) / u_projection_terms.y,
    -1.0);
  vec3 c = u_to_camera * ray;
  float rxy = length(c.xy);
  float theta = atan(rxy, c.z);
  if (theta > u_max_theta) {
    discard;
  }
  float t2 = theta * theta;
  float r = theta * (1.0 + t2 * (u_distortion.x + t2 * (u_distortion.y +
    t2 * (u_distortion.z + t2 * u_distortion.w))));
  vec2 direction = rxy > 1e-9 ? c.xy / rxy : vec2(0.0);
  vec2 uv = (u_lens.zw + u_lens.xy * r * direction) / u_image_size;
  if (uv.x < 0.0 || uv.x > 1.0 || uv.y < 0.0 || uv.y > 1.0) {
    discard;
  }
  // Image row 0 is texture row 0 (no flip on upload).
  gl_FragColor = texture2D(u_texture, uv);
}
`;

const EYES = ["left", "right"];
const MODES = ["raw", "straight", "look_around"];
const MODE_NAMES = {
  raw: "Raw fisheye",
  straight: "Straightened",
  look_around: "Look around",
};
// The label naming the view, after a switch and at the start.
const LABEL_MS = 2500;
const LABEL_SIZE = { width: 1024, height: 128 };
// Meters, head-locked: 1 m ahead, a little below the middle.
const LABEL_DISTANCE = 1.0;
const LABEL_HALF_EXTENT = [0.32, 0.04];
const LABEL_CENTER = [0.0, -0.2];
// Past this angle the lens model folds back on itself (and the image
// circle ends); nothing is drawn there.
const MAX_THETA = (105 * Math.PI) / 180;

// Used when the configuration misses the stereo-only sections.
const DEFAULT_CAMERA = { horizontal_fov: 79.4, vertical_fov: 50.1 };

function compile(gl, type, source) {
  const shader = gl.createShader(type);
  gl.shaderSource(shader, source);
  gl.compileShader(shader);
  if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
    throw new Error(gl.getShaderInfoLog(shader));
  }
  return shader;
}

function link(gl, vertexSource, fragmentSource) {
  const program = gl.createProgram();
  gl.attachShader(program, compile(gl, gl.VERTEX_SHADER, vertexSource));
  gl.attachShader(program, compile(gl, gl.FRAGMENT_SHADER, fragmentSource));
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    throw new Error(gl.getProgramInfoLog(program));
  }
  return program;
}

// 3x3 matrices as row-major arrays of rows.
function multiply(a, b) {
  return a.map((row) =>
    [0, 1, 2].map(
      (j) => row[0] * b[0][j] + row[1] * b[1][j] + row[2] * b[2][j],
    ),
  );
}

function transpose(m) {
  return [0, 1, 2].map((i) => [m[0][i], m[1][i], m[2][i]]);
}

function fromQuaternion({ x, y, z, w }) {
  return [
    [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
    [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
    [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
  ];
}

function aboutY(angle) {
  const c = Math.cos(angle);
  const s = Math.sin(angle);
  return [
    [c, 0, s],
    [0, 1, 0],
    [-s, 0, c],
  ];
}

// WebXR looks down -z with y up; OpenCV's camera looks down +z with y down.
const XR_TO_OPENCV = [
  [1, 0, 0],
  [0, -1, 0],
  [0, 0, -1],
];

// The views Y cycles through, each with everything drawing it needs:
// "stereo: views" as given, or one view per "stereo: modes" entry sharing
// the top-level camera, rectification and offsets. A straightened view
// without a rectification is left out; with nothing left, raw.
function stereoViews(configuration) {
  const stereo = configuration?.stereo || {};
  const shared = {
    name: stereo.name,
    pair: null,
    rectify: stereo.rectify,
    camera: configuration?.camera || DEFAULT_CAMERA,
    convergence: stereo.convergence || 0,
    vertical_align: stereo.vertical_align || 0,
  };
  let entries;
  if (Array.isArray(stereo.views)) {
    entries = stereo.views;
  } else if (Array.isArray(stereo.modes)) {
    entries = stereo.modes.map((mode) => ({ mode }));
  } else {
    entries = [{ mode: "raw" }];
  }
  const views = entries
    .filter((entry) => entry && typeof entry === "object")
    .map((entry) => ({
      ...shared,
      ...entry,
      camera: { ...shared.camera, ...(entry.camera || {}) },
    }))
    .filter(
      (view) =>
        MODES.includes(view.mode) && (view.mode === "raw" || view.rectify),
    );
  return views.length > 0 ? views : [{ ...shared, mode: "raw" }];
}

function describe(view) {
  return (view.name ? `${view.name} \u00b7 ` : "") + MODE_NAMES[view.mode];
}

class StereoPanel {
  #gl = null;
  #program = null;
  #buffer = null;
  #attributes = {};
  #uniforms = {};
  #textures = {};
  #sources = { left: null, right: null };
  #size = { width: 0, height: 0 };
  #configuration = null;
  #lens = { program: null, attributes: {}, uniforms: {} };
  #views = [];
  #view = null;
  #modeButton = false;
  // Rotation from the room to the straightened cameras' frame in the
  // look-around view: the head's heading when that view was picked.
  #roomToForward = null;
  #label = { texture: null, canvas: null, text: "", until: 0, dirty: false };

  constructor(configuration, tracks) {
    this.#configuration = configuration;
    // An eye the node is not sending simply has no source; the other
    // eye still draws, which beats a black screen in a headset.
    for (const eye of EYES) {
      const track = tracks ? tracks[eye] : null;
      this.#sources[eye] = track ? createVideoSource(track) : null;
    }
    this.#views = stereoViews(configuration);
    this.#view = this.#views[0];
    this.#showLabel();
  }

  // Only with something to switch between: a single view's mode is not
  // worth naming (and "raw" would misname images a camera node already
  // straightened).
  #showLabel() {
    const count = this.#views.length;
    if (count < 2) {
      return;
    }
    const index = this.#views.indexOf(this.#view) + 1;
    this.#label.text =
      describe(this.#view) +
      (count > 1 ? `  (${index} of ${count}, Y: next)` : "");
    this.#label.until = performance.now() + LABEL_MS;
    this.#label.dirty = true;
  }

  get mode() {
    return this.#view.mode;
  }

  // The camera pair the shown view wants ("stereo: views: pair"), or null.
  get cameraPair() {
    return this.#view.pair ?? null;
  }

  // Called every frame with whether the mode button (Y) is held. Returns
  // the new view's description on a press that changed it, otherwise null.
  setModeButton(pressed) {
    const press = pressed && !this.#modeButton;
    this.#modeButton = pressed;
    if (!press || this.#views.length < 2) {
      return null;
    }
    const next = (this.#views.indexOf(this.#view) + 1) % this.#views.length;
    this.#view = this.#views[next];
    this.#roomToForward = null;
    this.#showLabel();
    return describe(this.#view);
  }

  // Called once the WebXR session has created its WebGL context.
  attach(gl) {
    this.#gl = gl;
    const program = link(gl, VERTEX_SHADER, FRAGMENT_SHADER);
    this.#program = program;

    if (this.#views.some((view) => view.mode !== "raw")) {
      const lens = link(gl, LENS_VERTEX_SHADER, LENS_FRAGMENT_SHADER);
      this.#lens.program = lens;
      this.#lens.attributes.corner = gl.getAttribLocation(lens, "a_corner");
      for (const name of [
        "u_texture",
        "u_projection_terms",
        "u_to_camera",
        "u_lens",
        "u_distortion",
        "u_image_size",
        "u_max_theta",
      ]) {
        this.#lens.uniforms[name] = gl.getUniformLocation(lens, name);
      }
    }

    this.#attributes.corner = gl.getAttribLocation(program, "a_corner");
    for (const name of [
      "u_projection",
      "u_half_extent",
      "u_center",
      "u_distance",
      "u_uv_offset",
      "u_texture",
    ]) {
      this.#uniforms[name] = gl.getUniformLocation(program, name);
    }

    this.#buffer = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, this.#buffer);
    gl.bufferData(
      gl.ARRAY_BUFFER,
      new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]),
      gl.STATIC_DRAW,
    );

    for (const eye of EYES) {
      const texture = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, texture);
      // Not a power of two, so no mipmaps and no repeating.
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      this.#textures[eye] = texture;
    }
    // The vertical flip is done in the vertex shader instead.
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);

    this.#label.canvas = document.createElement("canvas");
    this.#label.canvas.width = LABEL_SIZE.width;
    this.#label.canvas.height = LABEL_SIZE.height;
    this.#label.texture = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, this.#label.texture);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  }

  #upload() {
    for (const eye of EYES) {
      const source = this.#sources[eye];
      if (!source) {
        continue;
      }
      // Keep the previous size when there is no new frame: the panel is
      // still showing the last one, so its shape must not change.
      const size = source.upload(this.#gl, this.#textures[eye]);
      if (size) {
        this.#size = size;
      }
    }
  }

  // Offsets are in source pixels to match a calibration; the shader
  // wants texture coordinates.
  #uvOffset(eye) {
    if (eye !== "right" || this.#size.width === 0) {
      return [0, 0];
    }
    return [
      this.#view.convergence / this.#size.width,
      this.#view.vertical_align / this.#size.height,
    ];
  }

  // `space` is the one "panel: lock" names (the head, for stereo);
  // `roomSpace` is the room, for the look-around view.
  render(session, space, frame, roomSpace) {
    if (!this.#gl || !this.#configuration) {
      return;
    }
    const lookAround = this.#view.mode === "look_around" && roomSpace;
    const pose = frame.getViewerPose(lookAround ? roomSpace : space);
    if (!pose) {
      return;
    }
    const gl = this.#gl;
    const layer = session.renderState.baseLayer;

    gl.bindFramebuffer(gl.FRAMEBUFFER, layer.framebuffer);
    // Transparent so passthrough shows around the panel.
    gl.clearColor(0.0, 0.0, 0.0, 0.0);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.disable(gl.DEPTH_TEST);

    this.#upload();

    if (this.#view.mode !== "raw" && this.#lens.program) {
      this.#renderStraightened(layer, pose, lookAround);
      this.#renderLabel(layer, lookAround ? frame.getViewerPose(space) : pose);
      return;
    }

    const distance = this.#configuration.panel.distance;
    const camera = this.#view.camera;
    const toRadians = Math.PI / 180.0;
    // The panel covers exactly the field of view it is given.
    const halfExtent = [
      distance * Math.tan((camera.horizontal_fov * toRadians) / 2.0),
      distance * Math.tan((camera.vertical_fov * toRadians) / 2.0),
    ];

    gl.useProgram(this.#program);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.#buffer);
    gl.enableVertexAttribArray(this.#attributes.corner);
    gl.vertexAttribPointer(this.#attributes.corner, 2, gl.FLOAT, false, 0, 0);
    gl.uniform2f(this.#uniforms.u_half_extent, halfExtent[0], halfExtent[1]);
    gl.uniform2f(this.#uniforms.u_center, 0.0, 0.0);
    gl.uniform1f(this.#uniforms.u_distance, distance);
    gl.uniform1i(this.#uniforms.u_texture, 0);
    gl.activeTexture(gl.TEXTURE0);

    for (const view of pose.views) {
      // "none" only happens on a monoscopic device.
      const eye = view.eye === "right" ? "right" : "left";
      const viewport = layer.getViewport(view);
      gl.viewport(viewport.x, viewport.y, viewport.width, viewport.height);
      gl.uniformMatrix4fv(
        this.#uniforms.u_projection,
        false,
        view.projectionMatrix,
      );
      const offset = this.#uvOffset(eye);
      gl.uniform2f(this.#uniforms.u_uv_offset, offset[0], offset[1]);
      gl.bindTexture(gl.TEXTURE_2D, this.#textures[eye]);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    }
    this.#renderLabel(layer, pose);
  }

  // The view's name, head-locked, for a moment after it changes. Drawn
  // with the flat panel's program: a small quad with a canvas texture.
  #renderLabel(layer, pose) {
    const label = this.#label;
    if (!pose || !label.texture || performance.now() > label.until) {
      return;
    }
    const gl = this.#gl;
    if (label.dirty) {
      const context = label.canvas.getContext("2d");
      const { width, height } = LABEL_SIZE;
      context.clearRect(0, 0, width, height);
      context.fillStyle = "rgba(0, 0, 0, 0.7)";
      context.beginPath();
      context.roundRect(0, 0, width, height, height / 2);
      context.fill();
      context.fillStyle = "#ffffff";
      context.font = "bold 56px sans-serif";
      context.textAlign = "center";
      context.textBaseline = "middle";
      context.fillText(label.text, width / 2, height / 2, width - 64);
      gl.bindTexture(gl.TEXTURE_2D, label.texture);
      gl.texImage2D(
        gl.TEXTURE_2D,
        0,
        gl.RGBA,
        gl.RGBA,
        gl.UNSIGNED_BYTE,
        label.canvas,
      );
      label.dirty = false;
    }
    gl.useProgram(this.#program);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.#buffer);
    gl.enableVertexAttribArray(this.#attributes.corner);
    gl.vertexAttribPointer(this.#attributes.corner, 2, gl.FLOAT, false, 0, 0);
    gl.uniform2f(
      this.#uniforms.u_half_extent,
      LABEL_HALF_EXTENT[0],
      LABEL_HALF_EXTENT[1],
    );
    gl.uniform2f(this.#uniforms.u_center, LABEL_CENTER[0], LABEL_CENTER[1]);
    gl.uniform1f(this.#uniforms.u_distance, LABEL_DISTANCE);
    gl.uniform2f(this.#uniforms.u_uv_offset, 0.0, 0.0);
    gl.uniform1i(this.#uniforms.u_texture, 0);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, label.texture);
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    for (const view of pose.views) {
      const viewport = layer.getViewport(view);
      gl.viewport(viewport.x, viewport.y, viewport.width, viewport.height);
      gl.uniformMatrix4fv(
        this.#uniforms.u_projection,
        false,
        view.projectionMatrix,
      );
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    }
    gl.disable(gl.BLEND);
  }

  #renderStraightened(layer, pose, lookAround) {
    const gl = this.#gl;
    const rectify = this.#view.rectify;
    const [[fx, , cx], [, fy, cy]] = rectify.K;
    const [k1 = 0, k2 = 0, k3 = 0, k4 = 0] = rectify.D;
    const uniforms = this.#lens.uniforms;

    if (lookAround && !this.#roomToForward) {
      // Face the way the head faces now, level: only its heading counts,
      // so the horizon stays where the cameras' is.
      const head = fromQuaternion(pose.transform.orientation);
      const heading = Math.atan2(head[0][2], head[2][2]);
      this.#roomToForward = aboutY(-heading);
    }

    gl.useProgram(this.#lens.program);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.#buffer);
    gl.enableVertexAttribArray(this.#lens.attributes.corner);
    gl.vertexAttribPointer(
      this.#lens.attributes.corner,
      2,
      gl.FLOAT,
      false,
      0,
      0,
    );
    gl.uniform1i(uniforms.u_texture, 0);
    gl.uniform4f(uniforms.u_lens, fx, fy, cx, cy);
    gl.uniform4f(uniforms.u_distortion, k1, k2, k3, k4);
    gl.uniform2f(
      uniforms.u_image_size,
      rectify.image_size[0],
      rectify.image_size[1],
    );
    gl.uniform1f(uniforms.u_max_theta, MAX_THETA);
    gl.activeTexture(gl.TEXTURE0);

    for (const view of pose.views) {
      const eye = view.eye === "right" ? "right" : "left";
      const viewport = layer.getViewport(view);
      gl.viewport(viewport.x, viewport.y, viewport.width, viewport.height);
      const p = view.projectionMatrix;
      gl.uniform4f(uniforms.u_projection_terms, p[0], p[5], p[8], p[9]);
      // Eye ray -> head (or room) -> level forward frame -> OpenCV axes ->
      // this camera's own frame (the rectification turns the camera into
      // the shared straight-ahead frame, so its transpose turns back).
      let toCamera = fromQuaternion(view.transform.orientation);
      if (lookAround) {
        toCamera = multiply(this.#roomToForward, toCamera);
      }
      toCamera = multiply(XR_TO_OPENCV, toCamera);
      toCamera = multiply(transpose(rectify[eye]), toCamera);
      // Column-major for WebGL.
      gl.uniformMatrix3fv(
        uniforms.u_to_camera,
        false,
        transpose(toCamera).flat(),
      );
      gl.bindTexture(gl.TEXTURE_2D, this.#textures[eye]);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    }
  }

  close() {
    for (const eye of EYES) {
      if (this.#sources[eye]) {
        this.#sources[eye].close();
        this.#sources[eye] = null;
      }
    }
  }
}

export function createStereoPanel(configuration, tracks) {
  return new StereoPanel(configuration, tracks);
}
