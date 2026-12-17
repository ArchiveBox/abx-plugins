import {ACESFilmicToneMapping, Box3, Color, DirectionalLight, Group, HemisphereLight, LoadingManager, Mesh, MeshStandardMaterial, PerspectiveCamera, Scene, Vector3, WebGLRenderer, OrbitControls, STLLoader, GLTFLoader, OBJLoader, PLYLoader, ThreeMFLoader, AMFLoader, ColladaLoader, FBXLoader, TDSLoader, USDLoader, VRMLLoader, unzipSync} from './three.bundle.js';

const canvas = document.getElementById('model');
const status = document.getElementById('status');
const format = document.body.dataset.modelFormat;
const source = new URL(document.body.dataset.modelUrl, location.href);
const directory = new URL('./', source);
const manager = new LoadingManager();
manager.setURLModifier((url) => {
  if (url.startsWith('data:') || url.startsWith('blob:')) return url;
  const saved = new URL(url, directory);
  if (saved.origin !== source.origin || !saved.pathname.startsWith(directory.pathname)) {
    throw new Error('Model references an asset outside its saved directory');
  }
  saved.searchParams.delete('preview');
  saved.searchParams.set('raw', '1');
  return saved.href;
});

// The directory already owns the filename, fullscreen and raw download actions.
if (window.name === 'file-preview') {
  document.body.classList.add('inline');
  document.querySelector('header').prepend(document.getElementById('model-info'));
}

const loaders = {
  '3ds': TDSLoader, amf: AMFLoader, dae: ColladaLoader, fbx: FBXLoader,
  vrml: VRMLLoader, wrl: VRMLLoader, usd: USDLoader, usda: USDLoader,
  usdc: USDLoader, usdz: USDLoader, vrm: GLTFLoader, gltf: GLTFLoader,
  glb: GLTFLoader, obj: OBJLoader, '3mf': ThreeMFLoader,
};

// Only read a prefix for engineering formats without a browser mesh loader.
// A CAD assembly can be several gigabytes even when its header is tiny.
async function previewDrawing() {
  document.querySelectorAll('header button').forEach(button => button.hidden = true);
  const limit = 4 * 1024 * 1024;
  const response = await fetch(source, {headers: {Range: 'bytes=0-' + (limit - 1)}});
  if (!response.ok) throw new Error(response.statusText);
  const reader = response.body.getReader();
  const bytes = new Uint8Array(limit);
  let length = 0;
  while (length < limit) {
    const {value, done} = await reader.read();
    if (done) break;
    const chunk = value.subarray(0, limit - length);
    bytes.set(chunk, length);
    length += chunk.length;
  }
  await reader.cancel();
  let data = bytes.subarray(0, length);
  const view = new DataView(bytes.buffer, 0, length);
  const total = response.headers.get('content-range')?.split('/').pop() || length;
  const info = document.getElementById('model-info');
  info.textContent = format.toUpperCase() + ' · ' + Number(total).toLocaleString() + ' bytes';
  if (format === 'kmz') {
    // Open only the KML document. NetworkLinks and remote overlays stay inert.
    const files = unzipSync(data, {filter: file => /\.kml$/i.test(file.name) && file.originalSize <= limit});
    data = Object.values(files)[0] || data;
  }
  const text = new TextDecoder().decode(data);
  const paths = [];
  if (format === 'geojson' && length == total) {
    const add = item => {
      if (!item) return;
      if (item.geometry) add(item.geometry);
      else if (item.features || item.geometries) (item.features || item.geometries).forEach(add);
      else if (item.coordinates) add(item.coordinates);
      else if (Array.isArray(item) && item.length) {
        if (typeof item[0] === 'number') paths.push([item]);
        else if (typeof item[0]?.[0] === 'number') paths.push(item);
        else item.forEach(add);
      }
    };
    add(JSON.parse(text));
  } else if (['gpx', 'kml', 'kmz', 'x3d'].includes(format)) {
    const xml = new DOMParser().parseFromString(text, 'application/xml');
    for (const line of xml.querySelectorAll('coordinates')) {
      paths.push(line.textContent.trim().split(/\s+/).map(pair => pair.split(',').map(Number)));
    }
    for (const segment of xml.querySelectorAll('trkseg, rte, gpx > wpt')) {
      const points = segment.matches('wpt') ? [segment] : segment.querySelectorAll('trkpt, rtept');
      paths.push([...points].map(point => [+point.getAttribute('lon'), +point.getAttribute('lat')]));
    }
    for (const item of xml.querySelectorAll('Coordinate[point]')) {
      const xyz = item.getAttribute('point').trim().split(/[\s,]+/).map(Number);
      for (let i = 0; i < xyz.length; i += 3) paths.push([xyz.slice(i, i + 2)]);
    }
  } else if (format === 'shp' || format === 'shx') {
    // Shapefile headers and record lengths are big endian, geometry is little endian.
    if (view.getInt32(0) !== 9994) throw new Error('Invalid shapefile header');
    const bounds = [36,44,52,60].map(offset => view.getFloat64(offset, true));
    if (format === 'shx') {
      const records = [];
      for (let i = 100; i + 8 <= length; i += 8) records.push([view.getUint32(i) * 2, view.getUint32(i + 4) * 2].join('\t'));
      return showSource('Bounds  ' + bounds.join(', ') + '\n\nOffset\tBytes\n' + records.join('\n'));
    }
    for (let i = 100, end; i + 12 <= length; i = end) {
      end = i + 8 + view.getUint32(i + 4) * 2;
      if (end > length) break;
      const type = view.getUint32(i + 8, true) % 10;
      const point = j => [view.getFloat64(j, true), view.getFloat64(j + 8, true)];
      if (type === 1) paths.push([point(i + 12)]);
      if (![3, 5, 8].includes(type)) continue;
      const parts = type === 8 ? 0 : view.getUint32(i + 44, true);
      const count = view.getUint32(i + (parts ? 48 : 44), true);
      const start = i + (parts ? 52 : 48) + parts * 4;
      if (start + count * 16 > end) continue;
      let part = 0;
      for (let j = 0; j < count; j++) {
        if (!parts || (part < parts && view.getUint32(i + 52 + part * 4, true) === j)) {
          paths.push([]);
          part++;
        }
        paths.at(-1)?.push(point(start + j * 16));
      }
    }
    if (!paths.length) return showSource('Bounds  ' + bounds.join(', '));
  }
  if (paths.some(line => line.length)) {
    let left = Infinity, bottom = Infinity, right = -Infinity, top = -Infinity;
    for (const line of paths) for (const [x, y] of line) {
      if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
      left = Math.min(left, x); right = Math.max(right, x);
      bottom = Math.min(bottom, y); top = Math.max(top, y);
    }
    const draw = () => {
      const w = canvas.width = canvas.clientWidth * devicePixelRatio;
      const h = canvas.height = canvas.clientHeight * devicePixelRatio;
      const scale = 0.9 * Math.min(w / (right - left || 1e-9), h / (top - bottom || 1e-9));
      const ctx = canvas.getContext('2d');
      ctx.strokeStyle = ctx.fillStyle = '#a51b55';
      ctx.lineWidth = 1.5 * devicePixelRatio;
      ctx.beginPath();
      for (const line of paths) line.forEach(([x,y], i) => {
        const X = w/2 + (x - (left + right)/2) * scale;
        const Y = h/2 - (y - (top + bottom)/2) * scale;
        if (line.length === 1) ctx.fillRect(X-2,Y-2,4,4);
        else if (i) ctx.lineTo(X,Y);
        else ctx.moveTo(X,Y);
      });
      ctx.stroke();
    };
    new ResizeObserver(draw).observe(canvas.parentElement);
    draw();
    canvas.dataset.state = 'ready';
    return;
  }
  if (!text.includes('\0')) return showSource(text);
  // Some proprietary formats embed a PNG preview alongside their binary records.
  const header = new TextDecoder('latin1').decode(data);
  const start = header.indexOf('\u2030PNG\r\n\x1a\n');
  const end = header.indexOf('IEND', start);
  if (start >= 0 && end > start) {
    const image = new Image();
    image.id = 'drawing';
    image.alt = document.title;
    image.src = URL.createObjectURL(new Blob([data.slice(start, end + 8)], {type: 'image/png'}));
    await image.decode();
    canvas.replaceWith(image);
    return;
  }
  // Preserve recognizable CAD properties, layer names and referenced parts.
  const strings = header.match(/[ -~]{5,}/g) || [];
  showSource([header.slice(0, 16).replace(/[^ -~]/g, '·'), ...strings.slice(0, 500)].join('\n'));
}

function showSource(text) {
  const pre = document.createElement('pre');
  pre.textContent = text;
  canvas.replaceWith(pre);
  document.querySelector('header').prepend(document.getElementById('model-info'));
}

async function previewModel() {
  const renderer = new WebGLRenderer({canvas, antialias: true});
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  renderer.toneMapping = ACESFilmicToneMapping;
  const scene = new Scene();
  scene.background = new Color('#f4f6f8');
  scene.add(new HemisphereLight(0xffffff, 0x58657a, 2.8));
  const key = new DirectionalLight(0xffffff, 3.2);
  key.position.set(3, 5, 4);
  scene.add(key);
  const fill = new DirectionalLight(0xffffff, 1.2);
  fill.position.set(-3, 1, -2);
  scene.add(fill);
  const camera = new PerspectiveCamera(40, 1, 0.01, 1000);
  const controls = new OrbitControls(camera, canvas);
  controls.screenSpacePanning = true;
  const render = () => {
    renderer.render(scene, camera);
    canvas.dataset.renderedTriangles = String(renderer.info.render.triangles);
  };
  let fittedAspect = 1;
  let fitDistance = () => 1;
  controls.addEventListener('change', render);
  const resize = () => {
    const {width, height} = canvas.parentElement.getBoundingClientRect();
    renderer.setSize(width, height, false);
    const nextAspect = width / height;
    // Preserve orbit and zoom while keeping the same framing across orientations.
    camera.position.sub(controls.target).multiplyScalar(fitDistance(nextAspect) / fitDistance(fittedAspect)).add(controls.target);
    camera.aspect = fittedAspect = nextAspect;
    camera.updateProjectionMatrix();
    render();
  };
  new ResizeObserver(resize).observe(canvas.parentElement);

  const material = new MeshStandardMaterial({color: 0xa51b55, metalness: 0.12, roughness: 0.65});
  let model;
  if (format === 'stl') model = new Mesh(await new STLLoader(manager).loadAsync(source.href), material);
  else if (format === 'ply') {
    const geometry = await new PLYLoader(manager).loadAsync(source.href);
    geometry.computeVertexNormals();
    if (geometry.hasAttribute('color')) material.vertexColors = true;
    model = new Mesh(geometry, material);
  } else {
    const result = await new loaders[format](manager).loadAsync(source.href);
    model = result.scene || result;
  }

  if (format === 'stl' || format === '3mf') model.rotation.x = -Math.PI / 2;
  const holder = new Group();
  holder.add(model);
  const bounds = new Box3().setFromObject(holder);
  if (bounds.isEmpty()) throw new Error('Model contains no geometry');
  const size = bounds.getSize(new Vector3());
  const center = bounds.getCenter(new Vector3());
  model.position.sub(center);
  scene.add(holder);
  let triangles = 0;
  let meshes = 0;
  holder.traverse(object => {
    if (!object.isMesh) return;
    meshes++;
    triangles += (object.geometry.index?.count || object.geometry.attributes.position.count) / 3;
  });
  if (!meshes) throw new Error('Model contains no meshes');
  const radius = size.length() / 2;
  if (!(radius > 0 && Number.isFinite(radius))) throw new Error('Model contains no bounded geometry');
  const direction = new Vector3(1, 0.65, 1).normalize();
  const right = new Vector3(direction.z, 0, -direction.x).normalize();
  const up = new Vector3().crossVectors(direction, right);
  fitDistance = aspect => {
    const vertical = Math.tan(camera.fov * Math.PI / 360);
    let distance = 0;
    for (const x of [-1, 1]) for (const y of [-1, 1]) for (const z of [-1, 1]) {
      const corner = new Vector3(x * size.x / 2, y * size.y / 2, z * size.z / 2);
      distance = Math.max(distance, corner.dot(direction) + Math.max(Math.abs(corner.dot(right)) / (vertical * aspect), Math.abs(corner.dot(up)) / vertical));
    }
    return distance * 1.1;
  };
  const reset = () => {
    camera.position.copy(direction).multiplyScalar(fitDistance(camera.aspect));
    camera.near = Math.max(radius / 1000, 0.00001);
    camera.far = radius * 100;
    camera.updateProjectionMatrix();
    controls.target.set(0, 0, 0);
    controls.minDistance = radius * 0.05;
    controls.maxDistance = radius * 30;
    controls.update();
    render();
  };
  resize();
  reset();
  document.getElementById('reset').addEventListener('click', reset);
  document.getElementById('wireframe').addEventListener('click', event => {
    const enabled = event.currentTarget.getAttribute('aria-pressed') !== 'true';
    event.currentTarget.setAttribute('aria-pressed', String(enabled));
    holder.traverse(object => {
      if (object.isMesh) for (const item of Array.isArray(object.material) ? object.material : [object.material]) item.wireframe = enabled;
    });
    render();
  });
  document.getElementById('model-info').textContent = `${format.toUpperCase()} · ${Math.round(triangles).toLocaleString()} triangles`;
  canvas.dataset.triangles = String(Math.round(triangles));
  canvas.dataset.meshes = String(meshes);
  canvas.dataset.state = 'ready';
}

try {
  if (Object.hasOwn(loaders, format) || format === 'stl' || format === 'ply') await previewModel();
  else await previewDrawing();
  status.hidden = true;
} catch (error) {
  canvas.dataset.state = 'error';
  status.setAttribute('role', 'alert');
  status.textContent = `Unable to render model: ${error.message}`;
}
