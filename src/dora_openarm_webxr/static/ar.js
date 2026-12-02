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

import { connect } from "./connection.js";
import { createHudPanel, PANELS } from "./hud.js";
import { createInstructionPanel } from "./instructions.js";
import { createCameraPanel } from "./panel.js";
import { createPanoramaView, layoutRearView } from "./panorama.js";
import { createStereoPanel } from "./stereo.js";
import { createWristPanels } from "./wrist.js";

// Used only when the node's view configuration cannot be read.
const FALLBACK_CONFIGURATION = {
  view: "mono",
  session: { mode: "immersive-ar" },
  panel: { lock: "room", distance: 1.3, width: 1.5 },
  wrist_panels: {
    enabled: true,
    distance: 1.0,
    width: 0.38,
    left_center: [-0.55, 0.0],
    right_center: [0.55, 0.0],
    zoom: 2.0,
  },
};

if (navigator.xr) {
  const startButton = document.getElementById("start");
  const logElement = document.getElementById("log");
  startButton.disabled = true;

  function showConnectionState(message, error = false) {
    startButton.textContent = message;
    if (error) {
      logElement.textContent = message;
    }
  }

  let connection = null;
  let runningSession = null;
  let configuration = null;
  let cameraPanel = null;
  let wristPanels = null;
  let instructionPanel = null;
  let hudPanel = null;

  // The node pushes its configuration as soon as the connection opens,
  // so this page needs no route of its own to read it: whoever serves
  // this file, the node still decides how it draws itself. The session
  // can only start once this has resolved, so the view and the panels
  // are always set by then.
  const sessionReady = connect({
    onState: (state) => showConnectionState(state),
  }).then((opened) => {
    connection = opened;
    logElement.textContent = `WebRTC transport: ${opened.protocol}`;
    configuration = opened.configuration || FALLBACK_CONFIGURATION;

    // How many images: the default "mono" draws one, "stereo" draws one
    // per eye, and "none" shows no camera at all. Where they hang is a
    // separate question, answered by "panel: lock" in the configuration.
    if (configuration.view === "theta360") {
      // Size the rear-view window and shift the robot panel so the pair stays
      // centered. This takes configuration from both modules.
      layoutRearView(
        configuration,
        PANELS.find(({ id }) => id === "robot"),
      );
      cameraPanel = createPanoramaView(configuration, opened.tracks.theta);
    } else if (configuration.view === "stereo") {
      cameraPanel = createStereoPanel(configuration, opened.tracks);
    } else if (configuration.view !== "none") {
      cameraPanel = createCameraPanel(configuration, opened.tracks.right);
    }
    // Wrist panels are enabled by default but remain invisible until their
    // Dora inputs supply JPEG frames. Set wrist_panels.enabled to false to
    // avoid opening their independent video stream altogether.
    if (configuration.wrist_panels?.enabled !== false) {
      wristPanels = createWristPanels(configuration, opened.tracks, {
        clears: cameraPanel === null,
      });
    }

    // Only a node started with --calibration wants the instructions, and
    // only it acts on the Y button, so the panel that asks for a head
    // turn is never in front of an operator whose Y button means
    // something else. Read after the view, since the panel has to know
    // whether a camera view is drawing the frame or it is the only one
    // there.
    if (opened.calibration.enabled) {
      instructionPanel = createInstructionPanel({
        clears: cameraPanel === null && wristPanels === null,
      });
    }
    hudPanel = createHudPanel({
      clears:
        cameraPanel === null &&
        wristPanels === null &&
        instructionPanel === null,
      reticleDistance: configuration.panel?.distance,
      distance: configuration.hud?.distance,
      // The gripper's force is drawn under the wrist videos, but the HUD's
      // socket is the only one carrying it. Join the modules here, where both
      // are available; wrist panels may be disabled by configuration.
      onGripperMode: (name, speedRadS, torqueNm) =>
        wristPanels?.setGripperMode(name, speedRadS, torqueNm),
    });

    // The node only speaks to say what came of a calibration run.
    opened.onCalibrationResult((message) => {
      if (instructionPanel) {
        instructionPanel.setResult(message);
      }
    });

    // Losing the connection ends the session: an operator left inside a
    // frozen view has no way to tell that nothing is reaching the robot.
    opened.onClose(() => {
      connection = null;
      showConnectionState("WebRTC disconnected", true);
      if (runningSession) {
        runningSession.end();
        runningSession = null;
      }
    });

    return configuration;
  });

  function sendControl(message) {
    if (connection) {
      connection.sendControl(message);
    }
  }

  function log(_message) {
    // document.getElementById("log").innerText += `${message}\n`;
    // sendControl({type: "log", message: `${message}`});
  }
  function onSessionEnd() {
    log("ended");
    if (cameraPanel) {
      cameraPanel.close();
    }
    if (wristPanels) {
      wristPanels.close();
    }
    if (hudPanel) {
      hudPanel.close();
    }
    runningSession = null;
    if (connection) {
      connection.close();
      connection = null;
    }
  }
  function onSelectStart(event) {
    const response = {
      type: "select-start",
      buttons: event.inputSource.gamepad.buttons,
      axes: event.inputSource.gamepad.axes,
    };
    sendControl(response);
  }
  function onSelect(event) {
    const response = {
      type: "select",
      buttons: event.inputSource.gamepad.buttons,
      axes: event.inputSource.gamepad.axes,
    };
    sendControl(response);
  }
  function onSelectEnd(event) {
    const response = {
      type: "select-end",
      buttons: event.inputSource.gamepad.buttons,
      axes: event.inputSource.gamepad.axes,
    };
    sendControl(response);
  }
  function onSqueezeStart(event) {
    const response = {
      type: "squeeze-start",
      buttons: event.inputSource.gamepad.buttons,
      axes: event.inputSource.gamepad.axes,
    };
    sendControl(response);
  }
  function onSqueeze(event) {
    const response = {
      type: "squeeze",
      buttons: event.inputSource.gamepad.buttons,
      axes: event.inputSource.gamepad.axes,
    };
    sendControl(response);
  }
  function onSqueezeEnd(event) {
    const response = {
      type: "squeeze-end",
      buttons: event.inputSource.gamepad.buttons,
      axes: event.inputSource.gamepad.axes,
    };
    sendControl(response);
  }
  function sendFrameResponse(response) {
    if (hudPanel) {
      const timerAction = hudPanel.setButton(response.button_x === true);
      if (timerAction) {
        // The server retains this state so a desktop monitor opened midway
        // through a run starts from the same timer value as the headset.
        response.hud_timer_action = timerAction;
      }
    }
    if (instructionPanel) {
      // An absent button is a released one, which is how the node reads
      // it too, so a controller that falls asleep or goes missing ends
      // the run on the panel just as it ends it there.
      instructionPanel.setPressed(response.button_y === true);
    }
    // Frames go on the unreliable channel, which numbers them: only the
    // newest pose is worth anything, so a lost one is dropped rather
    // than retransmitted behind the frames that follow it.
    if (connection) {
      connection.sendFrame(response);
    }
  }
  function sendFrame(session, space, time, frame) {
    const response = {
      type: "frame",
      time: time,
    };
    // Read before the controller check below, so a consumer driving something
    // from head motion keeps tracking while the controllers are off or asleep.
    // The hand poses are made relative to this pose by the node, so when it is
    // missing the node drops them and only the head keeps flowing.
    const viewerPose = frame.getViewerPose(space);
    if (viewerPose) {
      const transform = viewerPose.transform;
      response.pose_reference = {
        x: transform.position.x,
        y: transform.position.y,
        z: transform.position.z,
        qx: transform.orientation.x,
        qy: transform.orientation.y,
        qz: transform.orientation.z,
        qw: transform.orientation.w,
      };
    }
    if (session.inputSources.length < 2) {
      sendFrameResponse(response);
      return;
    }
    for (const source of session.inputSources) {
      if (source.handedness === "none") {
        continue;
      }
      const suffix = `_${source.handedness}`;
      // The target ray space is the OpenXR aim pose: its -Z points where
      // the controller points. The node maps the gripper onto that axis
      // directly, so it must not be the grip pose, whose -Z runs along the
      // handle and would turn the handle's tilt into the gripper's.
      const pose = frame.getPose(source.targetRaySpace, space);
      if (pose) {
        response[`pose${suffix}`] = {
          x: pose.transform.position.x,
          y: pose.transform.position.y,
          z: pose.transform.position.z,
          qx: pose.transform.orientation.x,
          qy: pose.transform.orientation.y,
          qz: pose.transform.orientation.z,
          qw: pose.transform.orientation.w,
        };
      }
      const gamepad = source.gamepad;
      if (gamepad) {
        if (
          source.profiles.includes("pico-4u") ||
          source.profiles.includes("meta-quest-touch-plus") ||
          source.profiles.includes("oculus-touch-v3")
        ) {
          const trigger = gamepad.buttons[0];
          response[`trigger${suffix}`] = trigger.value;

          // The squeeze sits next to the trigger under the xr-standard
          // mapping. Sent as its 0..1 value rather than a pressed flag, so
          // that a consumer can pick its own threshold.
          const grip = gamepad.buttons[1];
          if (grip) {
            response[`grip${suffix}`] = grip.value;
          }
          if (source.handedness === "right") {
            const a = gamepad.buttons[4];
            const b = gamepad.buttons[5];
            response.button_a = a.pressed;
            response.button_b = b.pressed;
          } else {
            const x = gamepad.buttons[4];
            const y = gamepad.buttons[5];
            response.button_x = x.pressed;
            response.button_y = y.pressed;
          }
        }
        // Send the whole array and let the node pick the pair it wants.
        // Testing the axes for truthiness, as this once did, meant the
        // joystick was never sent from a Quest at all: its Touch controllers
        // have no touchpad and report axes[0..1] as a constant 0, so the
        // check could never pass. A centred thumbstick reads exactly 0 too,
        // which would have gated out the resting position even on a device
        // that does have a touchpad.
        if (gamepad.axes.length >= 2) {
          response[`joystick${suffix}`] = Array.from(gamepad.axes);
        }
        // Pressing the thumbstick in enlarges that side's wrist panel, and
        // pressing it again puts it back. Kept in the page rather than sent
        // to the node: it changes how this view draws itself and nothing the
        // robot does. The press is the fourth button under the xr-standard
        // mapping; a controller without a stick has no such button, and
        // reporting it as released leaves the panels alone.
        wristPanels?.setZoomButton(
          source.handedness,
          gamepad.buttons[3]?.pressed === true,
        );
        // Y on the left controller cycles the stereo view's modes
        // ("stereo: modes"); a view with one mode ignores it. Kept in the
        // page like the wrist zoom: it changes only how the view draws.
        if (source.handedness === "left" && cameraPanel?.setModeButton) {
          const mode = cameraPanel.setModeButton(
            gamepad.buttons[5]?.pressed === true,
          );
          if (mode !== null) {
            sendControl({ type: "view-mode", mode });
          }
          // Every frame, not only on a change, so a switch node that starts
          // late or a page that reloads still agrees on the pair.
          const pair = cameraPanel.cameraPair;
          if (pair) {
            response.camera_pair = pair;
          }
        }
        // Off unless the view configuration asks for it: on the robot the
        // left stick drives the base, and the stick still reaches the node
        // here as well. Its forward axis is the fourth under the xr-standard
        // mapping.
        if (
          source.handedness === "left" &&
          configuration.hud?.adjust_with_left_joystick === true &&
          hudPanel &&
          gamepad.axes.length >= 4
        ) {
          const settled = hudPanel.adjustDistance(gamepad.axes[3], time);
          if (settled !== null) {
            // Printed by the node, so the value can go into the view
            // configuration.
            sendControl({ type: "hud-distance", value: settled });
          }
        }
      }
    }
    sendFrameResponse(response);
  }
  function onSessionStart(session) {
    runningSession = session;
    // TODO: Add device information
    const response = {
      type: "session-start",
    };
    sendControl(response);

    session.addEventListener("end", onSessionEnd);

    session.addEventListener("selectstart", onSelectStart);
    session.addEventListener("select", onSelect);
    session.addEventListener("selectend", onSelectEnd);

    session.addEventListener("squeezestart", onSqueezeStart);
    session.addEventListener("squeeze", onSqueeze);
    session.addEventListener("squeezeend", onSqueezeEnd);

    // The render state is needed to use immersive AR even when nothing
    // is drawn into it. The camera views draw their panel into it.
    const canvas = document.createElement("canvas");
    const gl = canvas.getContext("webgl", { xrCompatible: true });
    session.updateRenderState({ baseLayer: new XRWebGLLayer(session, gl) });
    if (cameraPanel) {
      cameraPanel.attach(gl);
    }
    if (wristPanels) {
      wristPanels.attach(gl);
    }
    if (instructionPanel) {
      instructionPanel.attach(gl);
    }
    if (hudPanel) {
      hudPanel.attach(gl);
    }

    Promise.all([
      // The hand poses and the head pose are both read in the
      // world-fixed local space, and the node makes the hand positions
      // relative to the head pose without inheriting the head rotation.
      // The panel hangs in whichever space "panel: lock" names: the
      // room is the local space, the head is the viewer space.
      session.requestReferenceSpace("viewer"),
      session.requestReferenceSpace("local"),
    ])
      .then(([viewerSpace, localSpace]) => {
        const panel = configuration.panel || {};
        const panelSpace =
          configuration.view === "theta360" || panel.lock !== "head"
            ? localSpace
            : viewerSpace;
        function onFrame(time, frame) {
          log(`sources: ${session.inputSources.length}`);
          sendFrame(session, localSpace, time, frame);
          if (cameraPanel) {
            cameraPanel.render(session, panelSpace, frame, localSpace);
          }
          if (wristPanels) {
            wristPanels.render(session, viewerSpace, frame);
          }
          // After the camera view, so the text is over the image rather
          // than cleared away with the rest of the frame, and always in
          // the viewer space so it stays readable through a head turn.
          if (instructionPanel) {
            instructionPanel.render(session, viewerSpace, frame);
          }
          if (hudPanel) {
            hudPanel.render(session, viewerSpace, frame);
          }
          session.requestAnimationFrame(onFrame);
        }
        session.requestAnimationFrame(onFrame);
      })
      .catch((error) => {
        alert(error);
      });
  }
  function onStart(mode) {
    navigator.xr
      .requestSession(mode)
      .then(onSessionStart)
      .catch((error) => {
        showConnectionState(`Could not start WebXR: ${error}`, true);
      });
  }

  // The session mode is configured with the head camera view so that
  // passthrough can be turned off without changing this file.
  sessionReady
    .then((configuration) => {
      const mode = configuration.session.mode;
      navigator.xr.isSessionSupported(mode).then((isSupported) => {
        if (isSupported) {
          // WebXR requires explicit user interaction on start. We use
          // button click here.
          startButton.addEventListener("click", () => {
            onStart(mode);
          });
          startButton.disabled = false;
          showConnectionState("Start");
        } else {
          showConnectionState(`${mode} is not supported`, true);
        }
      });
    })
    .catch((error) => {
      console.error(`cannot connect to the node: ${error}`);
      showConnectionState(`WebRTC connection failed: ${error}`, true);
    });
} else {
  const startButton = document.getElementById("start");
  startButton.disabled = true;
  startButton.textContent = "WebXR is not available";
}
