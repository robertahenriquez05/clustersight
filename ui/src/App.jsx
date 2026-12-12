import { useCallback, useEffect, useMemo, useState } from "react";
import { api, sim } from "./api.js";

const POLL_MS = 3000;
const STATES = ["healthy", "degraded", "draining", "in_repair", "returned"];
const LABEL = { healthy: "Healthy", degraded: "Degraded", draining: "Draining", in_repair: "In repair", returned: "Returned" };

function usePolling(fn, deps) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const load = useCallback(async () => {
    try {
      setData(await fn());
      setError(null);
    } catch (e) {
      setError(e.message);
    }
  }, deps); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    load();
    const t = setInterval(load, POLL_MS);
    return () => clearInterval(t);
  }, [load]);
  return [data, error, load];
}

const fmt = (v, digits = 0, unit = "") => (v === null || v === undefined ? "—" : `${v.toFixed(digits)}${unit}`);

export default function App() {
  const [nodes, nodesError, reloadNodes] = usePolling(api.nodes, []);
  const [alerts, , reloadAlerts] = usePolling(api.alerts, []);
  const [selected, setSelected] = useState(null);

  const nodeAlerts = useMemo(() => {
    const map = {};
    (alerts || []).filter((a) => a.node_id).forEach((a) => (map[a.node_id] = [...(map[a.node_id] || []), a]));
    return map;
  }, [alerts]);
  const facilityAlerts = (alerts || []).filter((a) => !a.node_id);
  const racks = useMemo(() => [...new Set((nodes || []).map((n) => n.rack))], [nodes]);
  const counts = STATES.map((s) => [s, (nodes || []).filter((n) => n.state === s).length]);

  const refresh = () => {
    reloadNodes();
    reloadAlerts();
  };

  return (
    <div className="app">
      <header>
        <div>
          <h1>ClusterSight</h1>
          <span className="sub">Operator console</span>
        </div>
        <div className="counts">
          {counts.map(([s, c]) => (
            <span key={s} className={`count ${s}`}>
              {LABEL[s]} <b>{c}</b>
            </span>
          ))}
        </div>
        <nav>
          <a href="http://localhost:3000" target="_blank" rel="noreferrer">Grafana</a>
          <a href="http://localhost:9090/alerts" target="_blank" rel="noreferrer">Prometheus</a>
        </nav>
      </header>

      {nodesError && <div className="banner error">API unreachable: {nodesError}</div>}
      {facilityAlerts.map((a) => (
        <FacilityBanner key={a.fingerprint} alert={a} />
      ))}

      <main>
        <section className="racks">
          {racks.map((rack) => (
            <div key={rack} className="rack">
              <h2>Rack {rack}</h2>
              <div className="grid">
                {nodes
                  .filter((n) => n.rack === rack)
                  .map((n) => (
                    <NodeTile
                      key={n.id}
                      node={n}
                      alerting={!!nodeAlerts[n.id]}
                      active={selected === n.id}
                      onClick={() => setSelected(n.id)}
                    />
                  ))}
              </div>
            </div>
          ))}
          <DemoControls selected={selected} racks={racks} onDone={refresh} />
        </section>

        <aside>
          {selected ? (
            <NodeDetail id={selected} alerts={nodeAlerts[selected] || []} onChanged={refresh} />
          ) : (
            <p className="empty">Select a node to see its telemetry, history, and actions.</p>
          )}
        </aside>
      </main>
    </div>
  );
}

function NodeTile({ node, alerting, active, onClick }) {
  const t = node.telemetry;
  return (
    <button className={`tile ${node.state} ${alerting ? "alerting" : ""} ${active ? "active" : ""}`} onClick={onClick}>
      <span className="id">{node.id}</span>
      <span className="state">{LABEL[node.state]}</span>
      <span className="metrics">
        {t.up === 0 ? "down" : `${fmt(t.max_gpu_temp_c, 0, "°C")} · ${fmt(t.jobs_running)} ${t.jobs_running === 1 ? "job" : "jobs"}`}
      </span>
    </button>
  );
}

function FacilityBanner({ alert }) {
  const [impact, setImpact] = useState(null);
  useEffect(() => {
    if (alert.rack) api.impact(alert.rack).then(setImpact).catch(() => setImpact(null));
  }, [alert.rack, alert.updated_at]);
  return (
    <div className="banner facility">
      <b>{alert.alertname}</b> {alert.summary}
      {impact && (
        <span className="impact">
          Impact: {impact.nodes} nodes · {impact.gpus} GPUs · {impact.jobs_at_risk} jobs at risk
        </span>
      )}
    </div>
  );
}

function NodeDetail({ id, alerts, onChanged }) {
  const [node, , reload] = usePolling(() => api.node(id), [id]);
  const [note, setNote] = useState("");
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setNote("");
    setResult(null);
  }, [id]);

  if (!node) return <p className="empty">Loading {id}…</p>;
  const t = node.telemetry;

  async function move(target) {
    setBusy(true);
    try {
      await api.transition(id, target, node.version, note || null);
      setResult({ ok: true, message: `Moved to ${LABEL[target]}` });
      setNote("");
    } catch (e) {
      setResult({ ok: false, message: e.message, code: e.code });
    } finally {
      setBusy(false);
      reload();
      onChanged();
    }
  }

  return (
    <div className="detail">
      <h2>
        {node.id} <span className={`pill ${node.state}`}>{LABEL[node.state]}</span>
      </h2>
      <div className="meta">Rack {node.rack} · version {node.version}</div>

      <dl className="telemetry">
        <div><dt>Hottest GPU</dt><dd>{fmt(t.max_gpu_temp_c, 1, " °C")}</dd></div>
        <div><dt>Jobs running</dt><dd>{fmt(t.jobs_running)}</dd></div>
        <div><dt>ECC errors (2 min)</dt><dd>{fmt(t.ecc_errors_recent)}</dd></div>
        <div><dt>Sustained load (1 min)</dt><dd>{t.sustained_load_1m == null ? "—" : `${Math.round(t.sustained_load_1m * 100)}%`}</dd></div>
      </dl>

      {alerts.length > 0 && (
        <ul className="alerts">
          {alerts.map((a) => (
            <li key={a.fingerprint}><b>{a.alertname}</b> {a.summary}</li>
          ))}
        </ul>
      )}

      <h3>Actions</h3>
      <textarea
        placeholder="Note (required for false alarms and repairs)"
        value={note}
        onChange={(e) => setNote(e.target.value)}
      />
      <div className="actions">
        {node.allowed_targets.map((target) => (
          <button key={target} disabled={busy} className={`action ${target}`} onClick={() => move(target)}>
            → {LABEL[target]}
          </button>
        ))}
      </div>
      {result && (
        <div className={`result ${result.ok ? "ok" : "fail"}`}>
          {!result.ok && <code>{result.code}</code>} {result.message}
        </div>
      )}

      <h3>History</h3>
      <ol className="history">
        {node.events.length === 0 && <li className="empty">No changes yet.</li>}
        {node.events.map((e) => (
          <li key={e.id}>
            <time>{new Date(e.created_at).toLocaleTimeString()}</time>
            <span>
              {LABEL[e.from_state]} → <b>{LABEL[e.to_state]}</b> by {e.actor}
            </span>
            {e.reason && <em>{e.reason}</em>}
          </li>
        ))}
      </ol>
    </div>
  );
}

function DemoControls({ selected, racks, onDone }) {
  const [msg, setMsg] = useState("");
  const run = async (label, fn) => {
    try {
      await fn();
      setMsg(`${label}: sent`);
    } catch (e) {
      setMsg(`${label}: ${e.message}`);
    }
    onDone();
  };
  return (
    <details className="demo">
      <summary>Demo: inject faults</summary>
      <div className="demo-row">
        {racks.map((r) => (
          <span key={r}>
            <button onClick={() => run(`Cooling failure rack ${r}`, () => sim.fault({ type: "cooling", rack: r }))}>
              Fail cooling {r}
            </button>
            <button onClick={() => run(`Restore cooling ${r}`, () => sim.clear(r))}>Restore {r}</button>
          </span>
        ))}
      </div>
      <div className="demo-row">
        <span className="hint">{selected ? `On ${selected}:` : "Select a node for node faults"}</span>
        {["hot_gpu", "ecc", "node_down"].map((type) => (
          <button key={type} disabled={!selected} onClick={() => run(`${type} on ${selected}`, () => sim.fault({ type, node: selected }))}>
            {type.replace("_", " ")}
          </button>
        ))}
      </div>
      {msg && <div className="hint">{msg}</div>}
    </details>
  );
}
