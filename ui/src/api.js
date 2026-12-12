// Small fetch helpers. /api goes to the ClusterSight API, /sim to the simulator's control port.

async function request(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    // FastAPI puts our {code, message} object in "detail".
    const detail = body.detail;
    const message = typeof detail === "object" ? detail.message : detail || res.statusText;
    const err = new Error(message);
    err.code = typeof detail === "object" ? detail.code : String(res.status);
    throw err;
  }
  return body;
}

export const api = {
  nodes: () => request("/api/nodes"),
  node: (id) => request(`/api/nodes/${id}`),
  alerts: () => request("/api/alerts"),
  impact: (rack) => request(`/api/impact?rack=${encodeURIComponent(rack)}`),
  transition: (id, target, expectedVersion, note) =>
    request(`/api/nodes/${id}/transition`, {
      method: "POST",
      body: JSON.stringify({ target, expected_version: expectedVersion, note }),
    }),
};

export const sim = {
  fault: (fault) => request("/sim/faults", { method: "POST", body: JSON.stringify(fault) }),
  clear: (rack) => request("/sim/faults/clear", { method: "POST", body: JSON.stringify(rack ? { rack } : {}) }),
};
