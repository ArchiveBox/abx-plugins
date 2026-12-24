import test from "node:test";
// Real capture acceptance: node check_capture.mjs /path/to/tlsnotary KEY
import fs from "node:fs";
import path from "node:path";
import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import { verifyArchivedReceipt, verifyReceipt, parseResponse, TRUSTED_PUBLIC_KEY, VERIFIER_KEYS } from "../hub/web/verify.mjs";
const dir = process.argv[2];
assert(dir, "Supply a capture directory and optionally a verifier public key");
await test(
  "verify a real compact receipt and reject tampering",
  { timeout: 15000 },
  async () => {
    const receipt = JSON.parse(fs.readFileSync(path.join(dir, "receipt.json")));
    const body = new Uint8Array(
      fs.readFileSync(path.join(dir, "response.http"))
    );
    const verified = process.argv[3] === undefined
      ? await verifyArchivedReceipt(receipt, body)
      : await verifyReceipt(receipt, body, process.argv[3]);
    const trustedKey = verified.publicKey;
    assert(verified.status >= 200 && verified.status < 300);
    assert(
      fs.statSync(path.join(dir, "receipt.json")).size < 2048,
      "Receipt must stay compact"
    );
    assert(
      !Object.hasOwn(receipt, "response") &&
        !Object.hasOwn(receipt, "transcript")
    );
    const changed = body.slice();
    changed[changed.length - 1] ^= 1;
    await assert.rejects(
      verifyReceipt(receipt, changed, trustedKey),
      /commitment/
    );
    await assert.rejects(
      verifyReceipt(receipt, body.slice(0, -1), trustedKey),
      /length/
    );
    const altered = structuredClone(receipt);
    const payload = Buffer.from(altered.payload, "base64");
    payload[15] ^= 1;
    altered.payload = payload.toString("base64");
    await assert.rejects(verifyReceipt(altered, body, trustedKey), /signature/);
    const wrongOpening = structuredClone(receipt);
    wrongOpening.blinder = Buffer.alloc(16).toString("base64");
    await assert.rejects(
      verifyReceipt(wrongOpening, body, trustedKey),
      /commitment/
    );
    const wrongKey = generateKeyPairSync("ed25519")
      .publicKey.export({ type: "spki", format: "der" })
      .toString("base64");
    await assert.rejects(verifyReceipt(receipt, body, wrongKey), /signature/);
    const encoded = parseResponse(body);
    console.log(
      JSON.stringify({
        server: verified.server_name,
        publicKey: trustedKey,
        status: verified.status,
        response_bytes: body.length,
        encoding: encoded.encoding || "identity",
        encoded_body_bytes: encoded.body.length,
        decoded_body_bytes: verified.body.length,
        receipt_bytes: fs.statSync(path.join(dir, "receipt.json")).size,
        tamper_checks: 5,
      })
    );
  }
);

await test("an archived receipt verifies with its original signing key", async () => {
  const fixture = path.join(import.meta.dirname, "fixtures/hacker-news");
  const receipt = JSON.parse(fs.readFileSync(path.join(fixture, "receipt.json")));
  const response = fs.readFileSync(path.join(fixture, "response.http"));
  const verified = await verifyArchivedReceipt(receipt, response);
  assert.equal(verified.publicKey, VERIFIER_KEYS[0].publicKey);
  assert.equal(verified.server_name, "news.ycombinator.com");
  await assert.rejects(verifyReceipt(receipt, response, TRUSTED_PUBLIC_KEY), /signature/);
  response[response.length - 1] ^= 1;
  await assert.rejects(verifyArchivedReceipt(receipt, response), /commitment/);
});

await test("real HTTP capture accepts coding case and legal trailers", () => {
  const response = fs.readFileSync(
    path.join(import.meta.dirname, "fixtures/hacker-news/response.http")
  );
  const parsed = parseResponse(response);
  const text = response.toString("latin1");
  for (const status of [304, 403, 429, 503]) {
    const rejected = Buffer.from(
      text.replace(/^(HTTP\/1\.[01] )\d{3}/, `$1${status}`),
      "latin1"
    );
    assert.throws(
      () => parseResponse(rejected),
      new RegExp(`Response is not a successful HTTP document \\(HTTP ${status}\\)`)
    );
  }
  assert(text.includes("Content-Encoding: gzip\r\n"));
  assert(text.endsWith("0\r\n\r\n"));
  const variedCase = Buffer.from(
    text.replace("Content-Encoding: gzip", "Content-Encoding: GZip"),
    "latin1"
  );
  assert.equal(parseResponse(variedCase).encoding, "gzip");
  const withTrailer = Buffer.from(
    text.slice(0, -2) + "X-Archive-Test: accepted\r\n\r\n",
    "latin1"
  );
  assert.deepEqual(parseResponse(withTrailer).body, parsed.body);
  const obsText = Buffer.from(
    text.slice(0, -2) + "X-Archive-Test: byte-\xe9\r\n\r\n",
    "latin1"
  );
  assert.deepEqual(parseResponse(obsText).body, parsed.body);
  const forbidden = Buffer.from(
    text.slice(0, -2) + "Content-Length: 0\r\n\r\n",
    "latin1"
  );
  assert.throws(() => parseResponse(forbidden), /Framing field/);
  assert.throws(() => parseResponse(withTrailer.subarray(0, -1)), /Incomplete/);
});
