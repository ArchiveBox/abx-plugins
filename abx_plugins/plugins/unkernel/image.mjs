import { HttpBase, loadKernelModule, bundledKernelUrl } from "./sdk/web.mjs";

// One read-only block cache and compiled module per crawl, shared verbatim
// with each snapshot's independent kernel and memory through MessagePorts.
const image = HttpBase.open(new URL("image.erofs", import.meta.url).href, {
  strict: true,
});
const kernel = loadKernelModule(bundledKernelUrl);
function connect(port) {
  port.onmessage = async ({ data, ports }) => {
    if (ports.length) return connect(ports[0]);
    try {
      const disk = await image;
      if (data.init)
        port.postMessage({
          id: data.id,
          size: disk.size,
          kernel: await kernel,
        });
      else {
        const bytes = (await disk.read(data.offset, data.length)).slice();
        port.postMessage({ id: data.id, bytes }, [bytes.buffer]);
      }
    } catch (error) {
      port.postMessage({ id: data.id, error: String(error) });
    }
  };
  port.start();
}
onmessage = (event) => connect(event.ports[0]);
