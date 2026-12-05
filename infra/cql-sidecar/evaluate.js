// Runs inside a worker thread so a runaway library can be killed by the parent (timeout) and is
// memory-capped (resourceLimits). Input: { libraries: [elm], main: id, patientBundle, parameters }.
'use strict';
const { parentPort, workerData } = require('node:worker_threads');
const cql = require('cql-execution');
const cqlfhir = require('cql-exec-fhir');
const FHIR_HELPERS = require('./FHIRHelpers-4.0.1.json');

function serialize(v) {
  if (v === null || v === undefined) return null;
  if (Array.isArray(v)) return v.map(serialize);
  if (typeof v !== 'object') return v;
  if (v._json !== undefined) {                                     // FHIR element/resource
    const j = v._json;
    // FHIR primitives are wrapped as {value, id?, extension?}: unwrap to the bare value.
    if (j && typeof j === 'object' && !Array.isArray(j) && 'value' in j &&
        Object.keys(j).every((k) => k === 'value' || k === 'id' || k === 'extension') &&
        (j.value === null || typeof j.value !== 'object')) return j.value;
    return j;
  }
  if (v.isDate || v.isDateTime) return v.toString();               // CQL temporal
  if (v.isQuantity) return { value: v.value, unit: v.unit };
  if (v.isCode) return { system: v.system, code: v.code, display: v.display };
  if (v.isInterval) return { low: serialize(v.low), high: serialize(v.high) };
  const out = {};
  for (const [k, x] of Object.entries(v)) if (!k.startsWith('_')) out[k] = serialize(x);
  return out;
}

(async () => {
try {
  const { libraries, main, patientBundle, parameters } = workerData;
  const byId = {};
  for (const elm of [FHIR_HELPERS, ...libraries]) byId[elm.library.identifier.id] = elm;
  if (!byId[main]) throw new Error(`main library ${main} not supplied`);
  const repo = new cql.Repository(byId);
  const lib = repo.resolve(main, byId[main].library.identifier.version);
  const executor = new cql.Executor(lib, new cql.CodeService({}), parameters || {});
  const source = cqlfhir.PatientSource.FHIRv401();
  source.loadBundles([patientBundle]);
  const results = await executor.exec(source);
  const patientResults = Object.values(results.patientResults)[0] || {};
  const out = {};
  for (const [name, value] of Object.entries(patientResults)) {
    if (name === 'Patient') continue;
    out[name] = serialize(value);
  }
  parentPort.postMessage({ ok: true, results: out });
} catch (e) {
  parentPort.postMessage({ ok: false, error: String(e && e.message || e) });
}
})();
