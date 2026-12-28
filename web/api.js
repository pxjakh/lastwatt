// Talks to the server. Errors always arrive as {code, message}; a lost connection becomes code OFFLINE.
export class Problem extends Error {
  constructor(code, message) { super(message); this.code = code; }
}

const pause = (ms) => new Promise((done) => setTimeout(done, ms));

async function call(method, path, body) {
  let answer;
  try {
    answer = await fetch(path, {
      method, credentials: 'same-origin',
      headers: body === undefined ? {} : { 'content-type': 'application/json' }, body,
    });
  } catch {
    throw new Problem('OFFLINE', 'The hub did not answer. Check the connection, then try again.');
  }
  const data = await answer.json().catch(() => null);
  if (answer.ok && data !== null) return data;
  throw new Problem(data?.code || 'INTERNAL', data?.message || 'The hub sent an answer this screen cannot read.');
}

export const get = (path) => call('GET', path);
export const post = (path, data) => call('POST', path, data === undefined ? undefined : JSON.stringify(data));

function freshKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('');
}

/** Send one command. A lost connection is tried once more with the same key, so it can never apply twice. */
export async function command(version, body) {
  const text = JSON.stringify({ schema_version: 1, idempotency_key: freshKey(), expected_version: version, body });
  try {
    return await call('POST', '/api/commands', text);
  } catch (err) {
    if (err.code !== 'OFFLINE') throw err;
    await pause(500);
    return call('POST', '/api/commands', text);
  }
}
