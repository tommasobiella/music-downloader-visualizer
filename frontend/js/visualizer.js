/**
 * Real-Time 2D Navier-Stokes Fluid Paint Visualizer (WebGL2)
 * - Incompressible Eulerian fluid simulation (Advection, Curl/Vorticity Confinement,
 *   Divergence, Jacobi Pressure Projection, Gradient Subtraction)
 * - Wet-paint specular shading on pure #000000 background
 * - Physically-driven audio injection:
 *     * 1-hit = 1 directional fluid splash burst (kick, snare, hi-hat, bass notes)
 *     * Continuous flowing fluid jets for vocals, strings/other, guitar, piano, bass sustain
 *     * Marked stereo pan deadzone (hardPan + panThreshold)
 */
(function (global) {
  "use strict";

  const TAU = Math.PI * 2;

  function hsvToRgbNorm(h, s, v) {
    h = ((h % 1) + 1) % 1;
    const i = Math.floor(h * 6);
    const f = h * 6 - i;
    const p = v * (1 - s);
    const q = v * (1 - f * s);
    const t = v * (1 - (1 - f) * s);
    let r = 0, g = 0, b = 0;
    switch (i % 6) {
      case 0: r = v; g = t; b = p; break;
      case 1: r = q; g = v; b = p; break;
      case 2: r = p; g = v; b = t; break;
      case 3: r = p; g = q; b = v; break;
      case 4: r = t; g = p; b = v; break;
      case 5: r = v; g = p; b = q; break;
    }
    return [r, g, b];
  }

  function rgbNormToCss(rgb) {
    const r = Math.max(0, Math.min(255, Math.round((rgb[0] || 0) * 255)));
    const g = Math.max(0, Math.min(255, Math.round((rgb[1] || 0) * 255)));
    const b = Math.max(0, Math.min(255, Math.round((rgb[2] || 0) * 255)));
    return `rgb(${r}, ${g}, ${b})`;
  }

  function lerpCircularHue(current, target, k) {
    const diff = ((target - current + 0.5) % 1.0 + 1.0) % 1.0 - 0.5;
    return (((current + diff * Math.min(1, k)) % 1.0) + 1.0) % 1.0;
  }

  function hardPan(pan, threshold = 0.38) {
    const ap = Math.abs(pan || 0);
    if (threshold <= 0) return Math.max(-1, Math.min(1, pan || 0));
    if (ap < threshold) return 0;
    const upper = Math.min(0.95, threshold + 0.42);
    const t = Math.min(1, (ap - threshold) / Math.max(0.05, upper - threshold));
    const smooth = t * t * (3 - 2 * t);
    return Math.sign(pan) * smooth;
  }

  // =========================================================================
  // GLSL Shaders (WebGL2 / GLSL ES 3.00)
  // =========================================================================

  const BASE_VERT = `#version 300 es
    precision highp float;
    layout(location = 0) in vec2 aPosition;
    out vec2 vUv;
    out vec2 vL;
    out vec2 vR;
    out vec2 vT;
    out vec2 vB;
    uniform vec2 texelSize;
    void main() {
      vUv = aPosition * 0.5 + 0.5;
      vL = vUv - vec2(texelSize.x, 0.0);
      vR = vUv + vec2(texelSize.x, 0.0);
      vT = vUv + vec2(0.0, texelSize.y);
      vB = vUv - vec2(0.0, texelSize.y);
      gl_Position = vec4(aPosition, 0.0, 1.0);
    }
  `;

  const CLEAR_FRAG = `#version 300 es
    precision highp float;
    in vec2 vUv;
    out vec4 fragColor;
    uniform sampler2D uTexture;
    uniform float value;
    void main() {
      fragColor = value * texture(uTexture, vUv);
    }
  `;

  const SPLAT_FRAG = `#version 300 es
    precision highp float;
    in vec2 vUv;
    out vec4 fragColor;
    uniform sampler2D uTarget;
    uniform float aspectRatio;
    uniform vec3 color;
    uniform vec2 point;
    uniform float radius;
    void main() {
      vec2 p = vUv - point;
      p.x *= aspectRatio;
      vec3 splat = exp(-dot(p, p) / max(1e-6, radius)) * color;
      vec3 base = texture(uTarget, vUv).xyz;
      fragColor = vec4(base + splat, 1.0);
    }
  `;

  const ADVECTION_FRAG = `#version 300 es
    precision highp float;
    in vec2 vUv;
    out vec4 fragColor;
    uniform sampler2D uVelocity;
    uniform sampler2D uSource;
    uniform vec2 texelSize;
    uniform float dt;
    uniform float dissipation;
    void main() {
      vec2 coord = vUv - dt * texture(uVelocity, vUv).xy * texelSize;
      vec4 result = texture(uSource, coord);
      float decay = 1.0 + dissipation * dt;
      fragColor = result / decay;
    }
  `;

  const DIVERGENCE_FRAG = `#version 300 es
    precision highp float;
    in vec2 vUv;
    in vec2 vL;
    in vec2 vR;
    in vec2 vT;
    in vec2 vB;
    out vec4 fragColor;
    uniform sampler2D uVelocity;
    void main() {
      float L = texture(uVelocity, vL).x;
      float R = texture(uVelocity, vR).x;
      float T = texture(uVelocity, vT).y;
      float B = texture(uVelocity, vB).y;
      vec2 C = texture(uVelocity, vUv).xy;
      if (vL.x < 0.0) L = -C.x;
      if (vR.x > 1.0) R = -C.x;
      if (vT.y > 1.0) T = -C.y;
      if (vB.y < 0.0) B = -C.y;
      float div = 0.5 * (R - L + T - B);
      fragColor = vec4(div, 0.0, 0.0, 1.0);
    }
  `;

  const CURL_FRAG = `#version 300 es
    precision highp float;
    in vec2 vUv;
    in vec2 vL;
    in vec2 vR;
    in vec2 vT;
    in vec2 vB;
    out vec4 fragColor;
    uniform sampler2D uVelocity;
    void main() {
      float L = texture(uVelocity, vL).y;
      float R = texture(uVelocity, vR).y;
      float T = texture(uVelocity, vT).x;
      float B = texture(uVelocity, vB).x;
      float vorticity = R - L - T + B;
      fragColor = vec4(0.5 * vorticity, 0.0, 0.0, 1.0);
    }
  `;

  const VORTICITY_FRAG = `#version 300 es
    precision highp float;
    in vec2 vUv;
    in vec2 vL;
    in vec2 vR;
    in vec2 vT;
    in vec2 vB;
    out vec4 fragColor;
    uniform sampler2D uVelocity;
    uniform sampler2D uCurl;
    uniform float curl;
    uniform float dt;
    void main() {
      float L = texture(uCurl, vL).x;
      float R = texture(uCurl, vR).x;
      float T = texture(uCurl, vT).x;
      float B = texture(uCurl, vB).x;
      float C = texture(uCurl, vUv).x;

      vec2 force = 0.5 * vec2(abs(T) - abs(B), abs(R) - abs(L));
      force /= length(force) + 0.0001;
      force *= curl * C;
      force.y *= -1.0;

      vec2 vel = texture(uVelocity, vUv).xy;
      vel += force * dt;
      vel = clamp(vel, vec2(-1000.0), vec2(1000.0));
      fragColor = vec4(vel, 0.0, 1.0);
    }
  `;

  const PRESSURE_FRAG = `#version 300 es
    precision highp float;
    in vec2 vUv;
    in vec2 vL;
    in vec2 vR;
    in vec2 vT;
    in vec2 vB;
    out vec4 fragColor;
    uniform sampler2D uPressure;
    uniform sampler2D uDivergence;
    void main() {
      float L = texture(uPressure, vL).x;
      float R = texture(uPressure, vR).x;
      float T = texture(uPressure, vT).x;
      float B = texture(uPressure, vB).x;
      float divergence = texture(uDivergence, vUv).x;
      float pressure = (L + R + B + T - divergence) * 0.25;
      fragColor = vec4(pressure, 0.0, 0.0, 1.0);
    }
  `;

  const GRADIENT_SUB_FRAG = `#version 300 es
    precision highp float;
    in vec2 vUv;
    in vec2 vL;
    in vec2 vR;
    in vec2 vT;
    in vec2 vB;
    out vec4 fragColor;
    uniform sampler2D uPressure;
    uniform sampler2D uVelocity;
    void main() {
      float L = texture(uPressure, vL).x;
      float R = texture(uPressure, vR).x;
      float T = texture(uPressure, vT).x;
      float B = texture(uPressure, vB).x;
      vec2 vel = texture(uVelocity, vUv).xy;
      vel -= vec2(R - L, T - B);
      fragColor = vec4(vel, 0.0, 1.0);
    }
  `;

  // Liquid paint display shader: preserves rich internal fluid veins without clipping to white
  const DISPLAY_FRAG = `#version 300 es
    precision highp float;
    in vec2 vUv;
    in vec2 vL;
    in vec2 vR;
    in vec2 vT;
    in vec2 vB;
    out vec4 fragColor;
    uniform sampler2D uTexture;
    uniform float uFade;
    uniform float uBrightness;
    void main() {
      vec3 c = max(vec3(0.0), texture(uTexture, vUv).rgb);
      vec3 lc = max(vec3(0.0), texture(uTexture, vL).rgb);
      vec3 rc = max(vec3(0.0), texture(uTexture, vR).rgb);
      vec3 tc = max(vec3(0.0), texture(uTexture, vT).rgb);
      vec3 bc = max(vec3(0.0), texture(uTexture, vB).rgb);

      float dC = length(c);
      float dx = length(rc) - length(lc);
      float dy = length(tc) - length(bc);

      // Preserve hue while compressing high pigment accumulation so veins stay clearly visible
      vec3 hueDir = dC > 1e-4 ? (c / dC) : vec3(0.0);
      float mappedLum = ((dC * 0.52) / (1.0 + dC * 0.72)) * (uBrightness * 2.20);
      vec3 col = hueDir * mappedLum;

      // Subtle fluid ridge shading from local pigment gradient (reveals internal swirls)
      vec3 normal = normalize(vec3(dx * 3.0, dy * 3.0, 0.42));
      vec3 lightDir = normalize(vec3(0.32, 0.55, 1.0));
      float diffuse = 0.82 + 0.28 * max(dot(normal, lightDir), 0.0);
      float spec = pow(max(dot(normal, lightDir), 0.0), 22.0);
      col = col * diffuse + hueDir * (spec * 0.14 * smoothstep(0.06, 0.45, dC));

      // Clean black floor (pure #000000 when silent)
      col *= smoothstep(0.004, 0.028, length(col)) * uFade;
      fragColor = vec4(col, 1.0);
    }
  `;

  // =========================================================================
  // WebGL2 Fluid Renderer
  // =========================================================================

  class FluidPaintVisualizer {
    constructor(canvas) {
      this.canvas = canvas;
      this.use2D = false;
      this.ctx2d = null;
      this._splashes2d = [];

      this.gl = null;
      if (canvas) {
        try {
          this.gl = canvas.getContext("webgl2", {
            alpha: false,
            antialias: false,
            depth: false,
            stencil: false,
            preserveDrawingBuffer: false,
            powerPreference: "high-performance",
          });
        } catch {
          this.gl = null;
        }
      }

      this.width = 1280;
      this.height = 720;
      this.phase = 0;

      // User settings (calibrated so 1.00x = user's ideal baseline)
      this.brightness = 1.0;    // 1.00x = 2.20x shader gain
      this.pushForce = 0.0;     // 0.00 = radial expansion in place
      this.turbulence = 1.0;    // 1.00x = curl 11.0 (old 0.20)
      this.splashScale = 1.0;
      this.persistence = 1.0;
      this.saturation = 1.0;    // 1.00x = 1.40x chroma saturation
      this.stereoSpread = 1.0;  // 0.00x..2.50x horizontal stereo spread
      this.hardPanEnabled = true;

      // Smoothed continuous audio envelopes
      this.sBass = 0;
      this.sVoice = 0;
      this.sStrings = 0;
      this.sGuitar = 0;
      this.sPiano = 0;
      this.displayFade = 0;

      this.sKeyHue = 0.58;
      this.sNoteHue = 0.55;
      this.sBassNoteHue = 0.62;

      // Strict refractory timers (1 hit = 1 fluid splash)
      this.kickCd = 0;
      this.snareCd = 0;
      this.hatCd = 0;
      this.bassCd = 0;
      this.bassSlot = 0;
      this.drumSideToggle = 1;

      this.latestFrame = null;
      this.running = false;
      this.rafId = null;
      this.lastTs = performance.now();

      this.resize = this.resize.bind(this);
      this._tick = this._tick.bind(this);
      this._onContextLost = (e) => {
        if (e && typeof e.preventDefault === "function") e.preventDefault();
        this._activate2DFallback();
      };

      if (this.canvas) {
        this.canvas.addEventListener("webglcontextlost", this._onContextLost, false);
      }

      if (this.gl) {
        this._initWebGL();
      } else {
        this._activate2DFallback();
      }
      global.addEventListener("resize", this.resize);
      this.resize();
    }

    _activate2DFallback() {
      if (this.use2D) return;
      this.use2D = true;
      this.gl = null;
      this.dye = null;
      this.velocity = null;
      this._splashes2d = [];

      let ctx = null;
      if (this.canvas) {
        try {
          ctx = this.canvas.getContext("2d", { alpha: false });
        } catch {
          ctx = null;
        }
        // If canvas already holds a WebGL2 context, swap in a fresh canvas for 2D rendering
        if (!ctx && this.canvas.parentNode) {
          const fresh = document.createElement("canvas");
          fresh.id = this.canvas.id;
          fresh.className = this.canvas.className;
          const aria = this.canvas.getAttribute("aria-label");
          if (aria) fresh.setAttribute("aria-label", aria);
          this.canvas.parentNode.replaceChild(fresh, this.canvas);
          this.canvas = fresh;
          try {
            ctx = this.canvas.getContext("2d", { alpha: false });
          } catch {
            ctx = null;
          }
        }
      }
      this.ctx2d = ctx;
      this.resize();
    }

    _compileShader(type, source) {
      const gl = this.gl;
      const sh = gl.createShader(type);
      gl.shaderSource(sh, source);
      gl.compileShader(sh);
      if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
        console.error("Shader compile error:", gl.getShaderInfoLog(sh));
      }
      return sh;
    }

    _createProgram(fragSrc) {
      const gl = this.gl;
      const prog = gl.createProgram();
      gl.attachShader(prog, this._vertShader);
      gl.attachShader(prog, this._compileShader(gl.FRAGMENT_SHADER, fragSrc));
      gl.linkProgram(prog);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
        console.error("Program link error:", gl.getProgramInfoLog(prog));
      }
      const uniforms = {};
      const count = gl.getProgramParameter(prog, gl.ACTIVE_UNIFORMS);
      for (let i = 0; i < count; i++) {
        const info = gl.getActiveUniform(prog, i);
        uniforms[info.name] = gl.getUniformLocation(prog, info.name);
      }
      return { program: prog, uniforms };
    }

    _createFBO(w, h, internalFormat, format, type, filter) {
      const gl = this.gl;
      gl.activeTexture(gl.TEXTURE0);
      const tex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, filter);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, filter);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texImage2D(gl.TEXTURE_2D, 0, internalFormat, w, h, 0, format, type, null);

      const fbo = gl.createFramebuffer();
      gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
      gl.viewport(0, 0, w, h);
      gl.clearColor(0, 0, 0, 1);
      gl.clear(gl.COLOR_BUFFER_BIT);

      return {
        texture: tex,
        fbo,
        width: w,
        height: h,
        texelSizeX: 1.0 / w,
        texelSizeY: 1.0 / h,
        attach(id) {
          gl.activeTexture(gl.TEXTURE0 + id);
          gl.bindTexture(gl.TEXTURE_2D, tex);
          return id;
        },
      };
    }

    _createDoubleFBO(w, h, internalFormat, format, type, filter) {
      let fbo1 = this._createFBO(w, h, internalFormat, format, type, filter);
      let fbo2 = this._createFBO(w, h, internalFormat, format, type, filter);
      return {
        width: w,
        height: h,
        texelSizeX: fbo1.texelSizeX,
        texelSizeY: fbo1.texelSizeY,
        get read() { return fbo1; },
        get write() { return fbo2; },
        swap() {
          const tmp = fbo1;
          fbo1 = fbo2;
          fbo2 = tmp;
        },
      };
    }

    _initWebGL() {
      const gl = this.gl;
      const colorFloatExt = gl.getExtension("EXT_color_buffer_float");
      if (!colorFloatExt) {
        this._activate2DFallback();
        return;
      }
      const linearExt = gl.getExtension("OES_texture_float_linear");
      this.texFilter = linearExt ? gl.LINEAR : gl.NEAREST;

      // Fullscreen triangle-strip quad
      const vao = gl.createVertexArray();
      gl.bindVertexArray(vao);
      const vbo = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
      this.vao = vao;

      this._vertShader = this._compileShader(gl.VERTEX_SHADER, BASE_VERT);
      this.progClear = this._createProgram(CLEAR_FRAG);
      this.progSplat = this._createProgram(SPLAT_FRAG);
      this.progAdvection = this._createProgram(ADVECTION_FRAG);
      this.progDivergence = this._createProgram(DIVERGENCE_FRAG);
      this.progCurl = this._createProgram(CURL_FRAG);
      this.progVorticity = this._createProgram(VORTICITY_FRAG);
      this.progPressure = this._createProgram(PRESSURE_FRAG);
      this.progGradSub = this._createProgram(GRADIENT_SUB_FRAG);
      this.progDisplay = this._createProgram(DISPLAY_FRAG);

      this._initFramebuffers();
    }

    _getResolution(baseRes) {
      const aspect = Math.max(0.5, this.width / Math.max(1, this.height));
      if (aspect >= 1) {
        return { width: Math.round(baseRes * aspect), height: baseRes };
      }
      return { width: baseRes, height: Math.round(baseRes / aspect) };
    }

    _initFramebuffers() {
      const gl = this.gl;
      if (!gl) return;
      const simRes = this._getResolution(192);
      const dyeRes = this._getResolution(768);
      const type = gl.HALF_FLOAT;
      const f = this.texFilter;

      this.velocity = this._createDoubleFBO(simRes.width, simRes.height, gl.RG16F, gl.RG, type, f);
      this.dye = this._createDoubleFBO(dyeRes.width, dyeRes.height, gl.RGBA16F, gl.RGBA, type, f);
      this.divergence = this._createFBO(simRes.width, simRes.height, gl.R16F, gl.RED, type, gl.NEAREST);
      this.curl = this._createFBO(simRes.width, simRes.height, gl.R16F, gl.RED, type, gl.NEAREST);
      this.pressure = this._createDoubleFBO(simRes.width, simRes.height, gl.R16F, gl.RED, type, gl.NEAREST);
    }

    _blit(target) {
      const gl = this.gl;
      if (target == null) {
        gl.viewport(0, 0, gl.drawingBufferWidth, gl.drawingBufferHeight);
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      } else {
        gl.viewport(0, 0, target.width, target.height);
        gl.bindFramebuffer(gl.FRAMEBUFFER, target.fbo);
      }
      gl.bindVertexArray(this.vao);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    }

    _splat(x, y, dx, dy, rgb, radius) {
      const gl = this.gl;
      if (!gl || !this.velocity) return;
      const aspect = this.width / Math.max(1, this.height);
      const prog = this.progSplat;
      gl.useProgram(prog.program);
      gl.uniform1f(prog.uniforms.aspectRatio, aspect);
      gl.uniform2f(prog.uniforms.point, x, y);

      // Inject velocity impulse
      gl.uniform1i(prog.uniforms.uTarget, this.velocity.read.attach(0));
      gl.uniform3f(prog.uniforms.color, dx, dy, 0.0);
      gl.uniform1f(prog.uniforms.radius, radius);
      this._blit(this.velocity.write);
      this.velocity.swap();

      // Inject pigment dye
      gl.uniform1i(prog.uniforms.uTarget, this.dye.read.attach(0));
      gl.uniform3f(prog.uniforms.color, rgb[0], rgb[1], rgb[2]);
      gl.uniform1f(prog.uniforms.radius, radius * 1.15);
      this._blit(this.dye.write);
      this.dye.swap();
    }

    /**
     * Localized viscous paint flick/splatter at (cx, cy):
     * Expands radially outward into short paint fingers and brakes quickly on the canvas
     * so each instrument stays cleanly in its own spatial region.
     */
    _splashBurst(cx, cy, rgb, power, baseRadius, jetCount) {
      const p = this.pushForce;
      const rScaled = baseRadius * this.splashScale;
      const jets = Math.max(4, Math.round(jetCount * (0.75 + 0.6 * this.turbulence)));

      // At pushForce = 0: pure radial expansion in place. At pushForce -> 1: strong random projection across canvas!
      const driftAngle = Math.random() * TAU;
      const driftSpd = p * p * power * 2.6;
      this._splat(cx, cy, Math.cos(driftAngle) * driftSpd, Math.sin(driftAngle) * driftSpd, rgb, rScaled);

      const radialMult = 0.65 + p * 2.2;
      const phaseOff = Math.random() * TAU;
      for (let i = 0; i < jets; i++) {
        const a = phaseOff + (i / jets) * TAU + (Math.random() - 0.5) * (0.24 + p * 0.6);
        const spd = power * radialMult * (0.55 + Math.random() * 0.7);
        const offset = Math.sqrt(rScaled) * 0.34;
        const jx = Math.max(0.04, Math.min(0.96, cx + Math.cos(a) * offset));
        const jy = Math.max(0.04, Math.min(0.96, cy + Math.sin(a) * offset));
        const jetCol = [rgb[0] * 0.88, rgb[1] * 0.88, rgb[2] * 0.88];
        this._splat(
          jx,
          jy,
          Math.cos(a) * spd + Math.cos(driftAngle) * driftSpd * 0.5,
          Math.sin(a) * spd + Math.sin(driftAngle) * driftSpd * 0.5,
          jetCol,
          rScaled * (0.22 + Math.random() * 0.18)
        );
      }
    }

    _pourPaint(cx, cy, rgb, intensity, baseRadius, phaseOffset) {
      const p = this.pushForce;
      const rScaled = baseRadius * this.splashScale;

      // At pushForce = 0: stays strictly in place expanding radially.
      // At high pushForce: adds energetic wandering fluid jet propulsion!
      const wanderAngle = phaseOffset * 2.7 + Math.sin(this.phase * 1.9 + phaseOffset) * 2.2;
      const pushSpd = p * p * (140.0 + 260.0 * intensity);
      const baseVx = Math.cos(wanderAngle) * pushSpd;
      const baseVy = Math.sin(wanderAngle) * pushSpd;

      this._splat(cx, cy, baseVx, baseVy, [rgb[0] * 0.65, rgb[1] * 0.65, rgb[2] * 0.65], rScaled);

      const spreadSpeed = (34.0 + 60.0 * intensity) * (0.65 + p * 1.45);
      const offset = Math.sqrt(rScaled) * 0.34;
      for (let i = 0; i < 5; i++) {
        const a = phaseOffset + i * (TAU / 5) + Math.sin(this.phase * 0.65 + i * 1.5) * 0.30;
        const px = Math.max(0.04, Math.min(0.96, cx + Math.cos(a) * offset));
        const py = Math.max(0.04, Math.min(0.96, cy + Math.sin(a) * offset));
        const lobeCol = [rgb[0] * 0.34, rgb[1] * 0.34, rgb[2] * 0.34];
        this._splat(
          px,
          py,
          baseVx * 0.6 + Math.cos(a) * spreadSpeed,
          baseVy * 0.6 + Math.sin(a) * spreadSpeed,
          lobeCol,
          rScaled * 0.56
        );
      }
    }

    _stepFluid(dt) {
      const gl = this.gl;
      if (!gl || !this.velocity) return;

      // Direct physical control from user settings:
      // turbulence: 1.00x = curl 11.0 (old 0.20), 0.00x = 0, 3.00x = 33
      const curlStrength = this.turbulence * 11.0;
      // pushForce (0..1) -> velocity friction 6.8 (stays in place) down to 1.0 (flies across canvas)
      const velDiss = 6.8 - this.pushForce * 5.8;
      // persistence (0.25..2.5) -> dye fade rate
      const dyeDiss = 2.0 / Math.max(0.25, this.persistence);

      // 1. Curl
      gl.useProgram(this.progCurl.program);
      gl.uniform2f(this.progCurl.uniforms.texelSize, this.velocity.texelSizeX, this.velocity.texelSizeY);
      gl.uniform1i(this.progCurl.uniforms.uVelocity, this.velocity.read.attach(0));
      this._blit(this.curl);

      // 2. Vorticity confinement (creates liquid tendrils & organic splatter curls)
      gl.useProgram(this.progVorticity.program);
      gl.uniform2f(this.progVorticity.uniforms.texelSize, this.velocity.texelSizeX, this.velocity.texelSizeY);
      gl.uniform1i(this.progVorticity.uniforms.uVelocity, this.velocity.read.attach(0));
      gl.uniform1i(this.progVorticity.uniforms.uCurl, this.curl.attach(1));
      gl.uniform1f(this.progVorticity.uniforms.curl, curlStrength);
      gl.uniform1f(this.progVorticity.uniforms.dt, dt);
      this._blit(this.velocity.write);
      this.velocity.swap();

      // 3. Divergence
      gl.useProgram(this.progDivergence.program);
      gl.uniform2f(this.progDivergence.uniforms.texelSize, this.velocity.texelSizeX, this.velocity.texelSizeY);
      gl.uniform1i(this.progDivergence.uniforms.uVelocity, this.velocity.read.attach(0));
      this._blit(this.divergence);

      // 4. Clear pressure partially (warm start)
      gl.useProgram(this.progClear.program);
      gl.uniform1i(this.progClear.uniforms.uTexture, this.pressure.read.attach(0));
      gl.uniform1f(this.progClear.uniforms.value, 0.8);
      this._blit(this.pressure.write);
      this.pressure.swap();

      // 5. Pressure Poisson solve (16 Jacobi iterations)
      gl.useProgram(this.progPressure.program);
      gl.uniform2f(this.progPressure.uniforms.texelSize, this.velocity.texelSizeX, this.velocity.texelSizeY);
      gl.uniform1i(this.progPressure.uniforms.uDivergence, this.divergence.attach(0));
      for (let i = 0; i < 16; i++) {
        gl.uniform1i(this.progPressure.uniforms.uPressure, this.pressure.read.attach(1));
        this._blit(this.pressure.write);
        this.pressure.swap();
      }

      // 6. Subtract pressure gradient (enforce incompressibility)
      gl.useProgram(this.progGradSub.program);
      gl.uniform2f(this.progGradSub.uniforms.texelSize, this.velocity.texelSizeX, this.velocity.texelSizeY);
      gl.uniform1i(this.progGradSub.uniforms.uPressure, this.pressure.read.attach(0));
      gl.uniform1i(this.progGradSub.uniforms.uVelocity, this.velocity.read.attach(1));
      this._blit(this.velocity.write);
      this.velocity.swap();

      // 7. Advect velocity
      gl.useProgram(this.progAdvection.program);
      gl.uniform2f(this.progAdvection.uniforms.texelSize, this.velocity.texelSizeX, this.velocity.texelSizeY);
      gl.uniform1i(this.progAdvection.uniforms.uVelocity, this.velocity.read.attach(0));
      gl.uniform1i(this.progAdvection.uniforms.uSource, this.velocity.read.attach(0));
      gl.uniform1f(this.progAdvection.uniforms.dt, dt);
      gl.uniform1f(this.progAdvection.uniforms.dissipation, velDiss);
      this._blit(this.velocity.write);
      this.velocity.swap();

      // 8. Advect dye
      gl.uniform2f(this.progAdvection.uniforms.texelSize, this.velocity.texelSizeX, this.velocity.texelSizeY);
      gl.uniform1i(this.progAdvection.uniforms.uVelocity, this.velocity.read.attach(0));
      gl.uniform1i(this.progAdvection.uniforms.uSource, this.dye.read.attach(1));
      gl.uniform1f(this.progAdvection.uniforms.dt, dt);
      gl.uniform1f(this.progAdvection.uniforms.dissipation, dyeDiss);
      this._blit(this.dye.write);
      this.dye.swap();
    }

    _clearFluid() {
      const gl = this.gl;
      if (!gl || !this.velocity) return;
      gl.useProgram(this.progClear.program);
      gl.uniform1f(this.progClear.uniforms.value, 0.0);
      gl.uniform1i(this.progClear.uniforms.uTexture, this.velocity.read.attach(0));
      this._blit(this.velocity.write);
      this.velocity.swap();
      gl.uniform1i(this.progClear.uniforms.uTexture, this.dye.read.attach(0));
      this._blit(this.dye.write);
      this.dye.swap();
    }

    setSettings(settings) {
      if (!settings) return;
      if (settings.brightness !== undefined) this.brightness = Number(settings.brightness);
      if (settings.pushForce !== undefined) this.pushForce = Number(settings.pushForce);
      if (settings.turbulence !== undefined) this.turbulence = Number(settings.turbulence);
      if (settings.splashScale !== undefined) this.splashScale = Number(settings.splashScale);
      if (settings.persistence !== undefined) this.persistence = Number(settings.persistence);
      if (settings.saturation !== undefined) this.saturation = Number(settings.saturation);
      if (settings.stereoSpread !== undefined) this.stereoSpread = Number(settings.stereoSpread);
      if (settings.hardPan !== undefined) this.hardPanEnabled = Boolean(settings.hardPan);
    }

    _panShift(panValue) {
      const spread = this.stereoSpread;
      if (spread <= 0.001) return 0;
      const raw = Math.max(-1, Math.min(1, panValue || 0));
      if (this.hardPanEnabled) {
        const th = 0.18;
        const ap = Math.abs(raw);
        if (ap < th) return 0;
        const norm = (ap - th) / (1.0 - th);
        const curved = Math.tanh(norm * 2.4);
        return Math.sign(raw) * Math.min(0.44, curved * 0.36 * spread);
      }
      return Math.max(-0.44, Math.min(0.44, Math.tanh(raw * 3.0) * 0.36 * spread));
    }

    getLegendPalette() {
      const satMult = this.saturation * 1.40;
      const sat = (baseS) => Math.max(0.05, Math.min(1.0, baseS * satMult));
      const colBass = hsvToRgbNorm(this.sKeyHue * 0.45 + this.sBassNoteHue * 0.55, sat(0.92), 0.95);
      const colOther = hsvToRgbNorm(this.sNoteHue, sat(0.88), 1.0);
      const colVocals = hsvToRgbNorm(this.sKeyHue + 0.38 + (this.sNoteHue - this.sKeyHue) * 0.2, sat(0.86), 1.0);
      const colDrums = hsvToRgbNorm(this.sKeyHue + 0.48, sat(0.48), 1.0);
      const colGuitar = hsvToRgbNorm(this.sKeyHue + 0.16, sat(0.92), 1.0);
      const colPiano = hsvToRgbNorm(this.sKeyHue + 0.72, sat(0.82), 1.0);
      return {
        vocals: rgbNormToCss(colVocals),
        drums: rgbNormToCss(colDrums),
        bass: rgbNormToCss(colBass),
        guitar: rgbNormToCss(colGuitar),
        piano: rgbNormToCss(colPiano),
        other: rgbNormToCss(colOther),
      };
    }

    pushFrame(frame) {
      this.latestFrame = frame;
    }

    start() {
      if (this.running) return;
      this.running = true;
      this.lastTs = performance.now();
      this.resize();
      this.rafId = global.requestAnimationFrame(this._tick);
    }

    stop() {
      this.running = false;
      if (this.rafId) {
        global.cancelAnimationFrame(this.rafId);
        this.rafId = null;
      }
    }

    resize() {
      if (!this.canvas) return;
      const rect = this.canvas.getBoundingClientRect();
      const w = rect.width > 10 ? rect.width : global.innerWidth;
      const h = rect.height > 10 ? rect.height : global.innerHeight;
      const dpr = Math.min(global.devicePixelRatio || 1, 2);
      const pw = Math.floor(w * dpr);
      const ph = Math.floor(h * dpr);
      if (this.canvas.width !== pw || this.canvas.height !== ph) {
        this.width = w;
        this.height = h;
        this.canvas.width = pw;
        this.canvas.height = ph;
        if (this.gl && !this.use2D) {
          this._initFramebuffers();
        } else if (this.use2D && this.ctx2d) {
          this.ctx2d.fillStyle = "#000000";
          this.ctx2d.fillRect(0, 0, pw, ph);
        }
      }
    }

    _spawn2DSplash(nx, ny, rgb, radiusNorm, alpha, power) {
      if (this._splashes2d.length >= 140) {
        this._splashes2d.shift();
      }
      const angle = Math.random() * TAU;
      const drift = this.pushForce * this.pushForce * (power || 0.35);
      this._splashes2d.push({
        x: Math.max(0.03, Math.min(0.97, nx)),
        y: Math.max(0.03, Math.min(0.97, 1.0 - ny)),
        vx: Math.cos(angle) * drift,
        vy: Math.sin(angle) * drift,
        r: Math.max(0.015, radiusNorm * this.splashScale),
        grow: 0.08 + this.turbulence * 0.05 + this.pushForce * 0.09,
        rgb: [rgb[0], rgb[1], rgb[2]],
        alpha: Math.min(1.0, alpha),
      });
    }

    _render2DFallback(dt, audio) {
      const ctx = this.ctx2d;
      if (!ctx || !this.canvas) return;
      const w = this.canvas.width;
      const h = this.canvas.height;
      const minDim = Math.max(1, Math.min(w, h));

      const isPlaying = audio && (audio.mode === "live" || !audio.isPaused);
      const act = isPlaying ? (audio.activity || 0) : 0;
      const lerp = (a, b, k) => a + (b - a) * Math.min(1, k);
      this.displayFade = lerp(this.displayFade, act > 0.005 ? 1.0 : 0.0, dt * (act > 0.005 ? 10 : 4));

      if (act <= 0.005) {
        this.sBass = this.sVoice = this.sStrings = this.sGuitar = this.sPiano = 0;
        if (this.displayFade < 0.01) {
          this._splashes2d.length = 0;
          ctx.globalCompositeOperation = "source-over";
          ctx.fillStyle = "#000000";
          ctx.fillRect(0, 0, w, h);
          return;
        }
      } else {
        this.kickCd = Math.max(0, this.kickCd - dt);
        this.snareCd = Math.max(0, this.snareCd - dt);
        this.hatCd = Math.max(0, this.hatCd - dt);
        this.bassCd = Math.max(0, this.bassCd - dt);

        const sm = 1 / Math.max(0.45, this.persistence);
        const isStemMode = Boolean(audio.isStemMode || audio.mode === "stem");
        const satMult = this.saturation * 1.40;
        const sat = (baseS) => Math.max(0.05, Math.min(1.0, baseS * satMult));

        this.sBass = lerp(this.sBass, audio.bassSustain || 0, dt * 10 * sm);
        this.sVoice = lerp(this.sVoice, audio.voiceEnergy || 0, dt * ((audio.voiceEnergy || 0) > this.sVoice ? 16 : 5.5 * sm));
        this.sStrings = lerp(this.sStrings, audio.stringsEnergy || 0, dt * 6 * sm);
        this.sGuitar = lerp(this.sGuitar, audio.guitarEnergy || 0, dt * 8 * sm);
        this.sPiano = lerp(this.sPiano, audio.pianoEnergy || 0, dt * 9 * sm);

        this.sKeyHue = lerpCircularHue(this.sKeyHue, audio.keyHue ?? 0.58, dt * 3.0);
        this.sNoteHue = lerpCircularHue(this.sNoteHue, audio.noteHue ?? 0.55, dt * 8.0);
        this.sBassNoteHue = lerpCircularHue(this.sBassNoteHue, audio.bassNoteHue ?? 0.62, dt * 6.0);
        this.phase += dt * (1.2 + this.sVoice * 1.4 + this.sStrings * 1.0 + (audio.kickHit || 0) * 1.2);

        const colBass = hsvToRgbNorm(this.sKeyHue * 0.45 + this.sBassNoteHue * 0.55, sat(0.92), 0.95);
        const colStrings = hsvToRgbNorm(this.sNoteHue, sat(0.88), 1.0);
        const colVoice = hsvToRgbNorm(this.sKeyHue + 0.38 + (this.sNoteHue - this.sKeyHue) * 0.2, sat(0.86), 1.0);
        const colKick = hsvToRgbNorm(this.sKeyHue + 0.52, sat(0.35), 1.0);
        const colSnare = hsvToRgbNorm(this.sKeyHue + 0.48, sat(0.48), 1.0);
        const colHat = hsvToRgbNorm(this.sKeyHue + 0.56, sat(0.25), 1.0);
        const colGuitar = hsvToRgbNorm(this.sKeyHue + 0.16, sat(0.92), 1.0);
        const colPiano = hsvToRgbNorm(this.sKeyHue + 0.72, sat(0.82), 1.0);

        if (!audio.isSpeechOnly) {
          const dShift = this._panShift(audio.percPan || 0);
          if ((audio.kickHit || 0) > 0.14 && this.kickCd <= 0) {
            this.kickCd = 0.14;
            const kx = Math.max(0.08, Math.min(0.92, 0.5 + dShift));
            this._spawn2DSplash(kx, 0.31, colKick, 0.11 + audio.kickHit * 0.08, 0.72, 0.45);
          }
          if ((audio.snareHit || 0) > 0.14 && this.snareCd <= 0) {
            this.snareCd = 0.12;
            this.drumSideToggle *= -1;
            const sx = dShift !== 0 ? Math.max(0.08, Math.min(0.92, 0.5 + dShift)) : 0.5 + this.drumSideToggle * 0.30;
            const sy = 0.70 + (Math.random() - 0.5) * 0.08;
            this._spawn2DSplash(sx, sy, colSnare, 0.08 + audio.snareHit * 0.06, 0.68, 0.40);
          }
          if ((audio.hihatHit || 0) > 0.15 && this.hatCd <= 0) {
            this.hatCd = 0.10;
            const side = dShift !== 0 ? Math.sign(dShift) : (Math.random() < 0.5 ? -1 : 1);
            const hx = dShift !== 0 ? Math.max(0.06, Math.min(0.94, 0.5 + dShift * 1.1)) : 0.5 + side * (0.34 + Math.random() * 0.10);
            const hy = 0.86 + (Math.random() - 0.5) * 0.05;
            this._spawn2DSplash(hx, hy, colHat, 0.045 + audio.hihatHit * 0.04, 0.62, 0.32);
          }
          if ((audio.bassOnset || 0) > 0.14 && this.bassCd <= 0) {
            this.bassCd = 0.16;
            const bShift = this._panShift(audio.bassPan || 0);
            const bx = bShift !== 0 ? Math.max(0.08, Math.min(0.92, 0.5 + bShift)) : 0.22 + (this.sBassNoteHue % 1.0) * 0.56;
            this._spawn2DSplash(bx, 0.12, colBass, 0.095 + audio.bassOnset * 0.06, 0.70, 0.36);
          }
        }

        const noteDrift = (this.sNoteHue - 0.5) * 0.14;
        if (!audio.isSpeechOnly && this.sBass > 0.025) {
          const bShift = this._panShift(audio.bassPan || 0);
          const bx = bShift !== 0 ? Math.max(0.08, Math.min(0.92, 0.5 + bShift)) : 0.28 + (this.sBassNoteHue % 1.0) * 0.44;
          this._spawn2DSplash(bx, 0.11, colBass, 0.08 + this.sBass * 0.07, 0.28 * this.sBass, 0.22);
        }
        if (!audio.isSpeechOnly && this.sStrings > 0.025) {
          const sShift = this._panShift(audio.stringsPan || 0);
          const sx = Math.max(0.10, Math.min(0.90, 0.5 + sShift + noteDrift));
          this._spawn2DSplash(sx, 0.82 + Math.sin(this.phase * 0.4) * 0.03, colStrings, 0.08 + this.sStrings * 0.07, 0.30 * this.sStrings, 0.24);
        }
        if ((isStemMode || audio.directStemHint === "guitar") && this.sGuitar > 0.025) {
          const gShift = this._panShift(audio.guitarPan || 0);
          const gxBase = gShift === 0 ? 0.22 : (this.hardPanEnabled ? 0.5 + gShift : Math.max(0.08, Math.min(0.92, 0.28 + gShift)));
          this._spawn2DSplash(gxBase + Math.sin(this.phase * 0.5) * 0.025, Math.max(0.28, Math.min(0.68, 0.48 + noteDrift)), colGuitar, 0.07 + this.sGuitar * 0.06, 0.32 * this.sGuitar, 0.25);
        }
        if ((isStemMode || audio.directStemHint === "piano") && this.sPiano > 0.025) {
          const pShift = this._panShift(audio.pianoPan || 0);
          const pxBase = pShift === 0 ? 0.78 : (this.hardPanEnabled ? 0.5 + pShift : Math.max(0.08, Math.min(0.92, 0.72 + pShift)));
          this._spawn2DSplash(pxBase + Math.cos(this.phase * 0.5) * 0.025, Math.max(0.28, Math.min(0.68, 0.50 - noteDrift)), colPiano, 0.07 + this.sPiano * 0.06, 0.32 * this.sPiano, 0.25);
        }
        if (this.sVoice > 0.02) {
          const vShift = this._panShift(audio.voicePan || 0);
          const vxPos = Math.max(0.10, Math.min(0.90, 0.5 + vShift + Math.sin(this.phase * 0.55) * 0.025));
          this._spawn2DSplash(vxPos, 0.53 + noteDrift * 0.45, colVoice, 0.09 + this.sVoice * 0.08, 0.36 * this.sVoice, 0.26);
        }
      }

      ctx.globalCompositeOperation = "source-over";
      ctx.fillStyle = "#000000";
      ctx.fillRect(0, 0, w, h);

      const decayRate = 1.6 / Math.max(0.25, this.persistence);
      const bright = Math.max(0.2, this.brightness);
      ctx.globalCompositeOperation = "lighter";

      for (let i = this._splashes2d.length - 1; i >= 0; i--) {
        const sp = this._splashes2d[i];
        sp.x += sp.vx * dt;
        sp.y += sp.vy * dt;
        sp.vx *= Math.max(0, 1 - dt * 2.2);
        sp.vy *= Math.max(0, 1 - dt * 2.2);
        sp.r += sp.grow * dt;
        sp.alpha -= sp.alpha * decayRate * dt + 0.015 * dt;
        if (sp.alpha <= 0.01) {
          this._splashes2d.splice(i, 1);
          continue;
        }
        const px = sp.x * w;
        const py = sp.y * h;
        const pr = Math.max(6, sp.r * minDim);
        const a = Math.min(0.95, sp.alpha * bright * this.displayFade);
        const r8 = Math.min(255, Math.round(sp.rgb[0] * 255));
        const g8 = Math.min(255, Math.round(sp.rgb[1] * 255));
        const b8 = Math.min(255, Math.round(sp.rgb[2] * 255));

        const grad = ctx.createRadialGradient(px, py, 0, px, py, pr);
        grad.addColorStop(0, `rgba(${r8}, ${g8}, ${b8}, ${a.toFixed(3)})`);
        grad.addColorStop(0.55, `rgba(${r8}, ${g8}, ${b8}, ${(a * 0.42).toFixed(3)})`);
        grad.addColorStop(1, `rgba(${r8}, ${g8}, ${b8}, 0)`);
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.arc(px, py, pr, 0, TAU);
        ctx.fill();
      }
      ctx.globalCompositeOperation = "source-over";
    }

    _tick(ts) {
      if (!this.running) return;
      const dt = Math.min(0.033, Math.max(0.004, (ts - this.lastTs) / 1000));
      this.lastTs = ts;
      this.render(dt, this.latestFrame || { activity: 0, isSilent: true });
      this.rafId = global.requestAnimationFrame(this._tick);
    }

    render(dt, audio) {
      if (this.use2D || !this.gl || !this.dye) {
        if (!this.use2D) this._activate2DFallback();
        this._render2DFallback(dt, audio);
        return;
      }
      const gl = this.gl;

      const isPlaying = audio && (audio.mode === "live" || !audio.isPaused);
      const act = isPlaying ? (audio.activity || 0) : 0;

      const lerp = (a, b, k) => a + (b - a) * Math.min(1, k);
      this.displayFade = lerp(this.displayFade, act > 0.005 ? 1.0 : 0.0, dt * (act > 0.005 ? 10 : 4));

      if (act <= 0.005) {
        this.sBass = this.sVoice = this.sStrings = this.sGuitar = this.sPiano = 0;
        if (this.displayFade < 0.01) {
          this._clearFluid();
          gl.viewport(0, 0, gl.drawingBufferWidth, gl.drawingBufferHeight);
          gl.bindFramebuffer(gl.FRAMEBUFFER, null);
          gl.clearColor(0, 0, 0, 1);
          gl.clear(gl.COLOR_BUFFER_BIT);
          return;
        }
        this._stepFluid(dt);
      } else {
        this.kickCd = Math.max(0, this.kickCd - dt);
        this.snareCd = Math.max(0, this.snareCd - dt);
        this.hatCd = Math.max(0, this.hatCd - dt);
        this.bassCd = Math.max(0, this.bassCd - dt);

        const sm = 1 / Math.max(0.45, this.persistence);
        const isStemMode = Boolean(audio.isStemMode || audio.mode === "stem");
        const satMult = this.saturation * 1.40; // 1.00x = old 1.40x rich baseline
        const sat = (baseS) => Math.max(0.05, Math.min(1.0, baseS * satMult));

        this.sBass = lerp(this.sBass, audio.bassSustain || 0, dt * 10 * sm);
        this.sVoice = lerp(this.sVoice, audio.voiceEnergy || 0, dt * ((audio.voiceEnergy || 0) > this.sVoice ? 16 : 5.5 * sm));
        this.sStrings = lerp(this.sStrings, audio.stringsEnergy || 0, dt * 6 * sm);
        this.sGuitar = lerp(this.sGuitar, audio.guitarEnergy || 0, dt * 8 * sm);
        this.sPiano = lerp(this.sPiano, audio.pianoEnergy || 0, dt * 9 * sm);

        this.sKeyHue = lerpCircularHue(this.sKeyHue, audio.keyHue ?? 0.58, dt * 3.0);
        this.sNoteHue = lerpCircularHue(this.sNoteHue, audio.noteHue ?? 0.55, dt * 8.0);
        this.sBassNoteHue = lerpCircularHue(this.sBassNoteHue, audio.bassNoteHue ?? 0.62, dt * 6.0);

        this.phase += dt * (1.2 + this.sVoice * 1.4 + this.sStrings * 1.0 + (audio.kickHit || 0) * 1.2);

        const colBass = hsvToRgbNorm(this.sKeyHue * 0.45 + this.sBassNoteHue * 0.55, sat(0.92), 0.95);
        const colStrings = hsvToRgbNorm(this.sNoteHue, sat(0.88), 1.0);
        const colVoice = hsvToRgbNorm(this.sKeyHue + 0.38 + (this.sNoteHue - this.sKeyHue) * 0.2, sat(0.86), 1.0);
        const colKick = hsvToRgbNorm(this.sKeyHue + 0.52, sat(0.35), 1.0);
        const colSnare = hsvToRgbNorm(this.sKeyHue + 0.48, sat(0.48), 1.0);
        const colHat = hsvToRgbNorm(this.sKeyHue + 0.56, sat(0.25), 1.0);
        const colGuitar = hsvToRgbNorm(this.sKeyHue + 0.16, sat(0.92), 1.0);
        const colPiano = hsvToRgbNorm(this.sKeyHue + 0.72, sat(0.82), 1.0);

        // === 1. PERCUSSIONS: 1 HIT = 1 EXPANSIVE PAINT SPLATTER ===
        // Separated physically from Bass (Kick at y=0.31, Bass along bottom y=0.11..0.15)
        if (!audio.isSpeechOnly) {
          const dShift = this._panShift(audio.percPan || 0);

          // Kick (lower-mid center, clear of bass floor, blooms wide)
          if ((audio.kickHit || 0) > 0.14 && this.kickCd <= 0) {
            this.kickCd = 0.14;
            const kx = Math.max(0.08, Math.min(0.92, 0.5 + dShift));
            this._splashBurst(kx, 0.31, [colKick[0] * 0.72, colKick[1] * 0.72, colKick[2] * 0.72], 175 + audio.kickHit * 110, 0.0052, 8);
          }

          // Snare (outer mid-upper flanks, fills the space between center and upper corners)
          if ((audio.snareHit || 0) > 0.14 && this.snareCd <= 0) {
            this.snareCd = 0.12;
            this.drumSideToggle *= -1;
            const sx = dShift !== 0
              ? Math.max(0.08, Math.min(0.92, 0.5 + dShift))
              : 0.5 + this.drumSideToggle * 0.30;
            const sy = 0.70 + (Math.random() - 0.5) * 0.08;
            this._splashBurst(sx, sy, [colSnare[0] * 0.75, colSnare[1] * 0.75, colSnare[2] * 0.75], 150 + audio.snareHit * 95, 0.0032, 6);
          }

          // Hi-hat (wide upper corners, 1 crisp flick)
          if ((audio.hihatHit || 0) > 0.15 && this.hatCd <= 0) {
            this.hatCd = 0.10;
            const side = dShift !== 0 ? Math.sign(dShift) : (Math.random() < 0.5 ? -1 : 1);
            const hx = dShift !== 0
              ? Math.max(0.06, Math.min(0.94, 0.5 + dShift * 1.1))
              : 0.5 + side * (0.34 + Math.random() * 0.10);
            const hy = 0.86 + (Math.random() - 0.5) * 0.05;
            this._splashBurst(hx, hy, [colHat[0] * 0.75, colHat[1] * 0.75, colHat[2] * 0.75], 110 + audio.hihatHit * 70, 0.0016, 4);
          }

          // Bass Notes (bottom horizon, mapped deterministically by bass note pitch or stereo pan)
          if ((audio.bassOnset || 0) > 0.14 && this.bassCd <= 0) {
            this.bassCd = 0.16;
            const bShift = this._panShift(audio.bassPan || 0);
            const notePos = 0.22 + (this.sBassNoteHue % 1.0) * 0.56;
            const bx = bShift !== 0 ? Math.max(0.08, Math.min(0.92, 0.5 + bShift)) : notePos;
            const noteCol = hsvToRgbNorm(this.sKeyHue * 0.4 + this.sBassNoteHue * 0.6, sat(0.92), 0.82);
            this._splashBurst(bx, 0.12, [noteCol[0] * 0.75, noteCol[1] * 0.75, noteCol[2] * 0.75], 130 + audio.bassOnset * 85, 0.0040, 6);
          }
        }

        // === 2. CONTINUOUS PAINT POURING (Note-guided spatial drift + real Stereo Separation) ===
        const flowScale = dt * 60.0;
        const noteDrift = (this.sNoteHue - 0.5) * 0.14;

        // Bass foundation: wide bottom horizon (separate from kick at y=0.31)
        if (!audio.isSpeechOnly && this.sBass > 0.018) {
          const bShift = this._panShift(audio.bassPan || 0);
          const bx = bShift !== 0
            ? Math.max(0.08, Math.min(0.92, 0.5 + bShift))
            : (0.28 + (this.sBassNoteHue % 1.0) * 0.44);
          const k = 0.11 * this.sBass * flowScale;
          this._pourPaint(bx, 0.11, [colBass[0] * k, colBass[1] * k, colBass[2] * k], this.sBass, 0.0044, this.phase * 0.25);
        }

        // Strings / Other: expansive upper canopy drifting softly with melody note & stereo pan
        if (!audio.isSpeechOnly && this.sStrings > 0.018) {
          const sShift = this._panShift(audio.stringsPan || 0);
          const sx = Math.max(0.10, Math.min(0.90, 0.5 + sShift + noteDrift));
          const sy = 0.82 + Math.sin(this.phase * 0.4) * 0.03;
          const k = 0.14 * this.sStrings * flowScale;
          this._pourPaint(sx, sy, [colStrings[0] * k, colStrings[1] * k, colStrings[2] * k], this.sStrings, 0.0044, this.phase * 0.3 + 1.2);
        }

        // Guitar: left wing when centered, moves freely across canvas when stereo-panned
        if ((isStemMode || audio.directStemHint === "guitar") && this.sGuitar > 0.018) {
          const gShift = this._panShift(audio.guitarPan || 0);
          const gxBase = gShift === 0 ? 0.22 : (this.hardPanEnabled ? 0.5 + gShift : Math.max(0.08, Math.min(0.92, 0.28 + gShift)));
          const gx = gxBase + Math.sin(this.phase * 0.5) * 0.025;
          const gy = Math.max(0.28, Math.min(0.68, 0.48 + noteDrift));
          const k = 0.15 * this.sGuitar * flowScale;
          this._pourPaint(gx, gy, [colGuitar[0] * k, colGuitar[1] * k, colGuitar[2] * k], this.sGuitar, 0.0038, this.phase * 0.45 + 2.5);
        }

        // Piano: right wing when centered, moves freely across canvas when stereo-panned
        if ((isStemMode || audio.directStemHint === "piano") && this.sPiano > 0.018) {
          const pShift = this._panShift(audio.pianoPan || 0);
          const pxBase = pShift === 0 ? 0.78 : (this.hardPanEnabled ? 0.5 + pShift : Math.max(0.08, Math.min(0.92, 0.72 + pShift)));
          const px = pxBase + Math.cos(this.phase * 0.5) * 0.025;
          const py = Math.max(0.28, Math.min(0.68, 0.50 - noteDrift));
          const k = 0.15 * this.sPiano * flowScale;
          this._pourPaint(px, py, [colPiano[0] * k, colPiano[1] * k, colPiano[2] * k], this.sPiano, 0.0038, this.phase * 0.45 + 4.1);
        }

        // Vocals: hero center-mid canvas, blooms wide and shifts clearly with stereo pan
        if (this.sVoice > 0.015) {
          const vShift = this._panShift(audio.voicePan || 0);
          const vxPos = Math.max(0.10, Math.min(0.90, 0.5 + vShift + Math.sin(this.phase * 0.55) * 0.025));
          const vyPos = 0.53 + noteDrift * 0.45;
          const k = 0.17 * this.sVoice * flowScale;
          this._pourPaint(vxPos, vyPos, [colVoice[0] * k, colVoice[1] * k, colVoice[2] * k], this.sVoice, 0.0048, this.phase * 0.5);
        }

        this._stepFluid(dt);
      }

      // === 3. DISPLAY PASS (Wet liquid shading on pure #000000) ===
      gl.useProgram(this.progDisplay.program);
      gl.uniform2f(this.progDisplay.uniforms.texelSize, this.dye.texelSizeX, this.dye.texelSizeY);
      gl.uniform1i(this.progDisplay.uniforms.uTexture, this.dye.read.attach(0));
      gl.uniform1f(this.progDisplay.uniforms.uFade, this.displayFade);
      gl.uniform1f(this.progDisplay.uniforms.uBrightness, this.brightness);
      this._blit(null);
    }
  }

  global.PaintSplashVisualizer = FluidPaintVisualizer;
  global.AetherVJRenderer = FluidPaintVisualizer;
})(window);
