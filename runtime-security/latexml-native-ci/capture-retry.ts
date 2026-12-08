import { constants } from 'node:fs';
import { lstat, open, readFile, realpath, rename, writeFile } from 'node:fs/promises';
import { dirname, join, resolve } from 'node:path';
import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';

const stages = ['source-check', 'native-check', 'input-capture', 'input-pin', 'prepare',
  'bootstrap', 'native-run', 'caller-export', 'evidence-export', 'evidence-check'];
const runnerHash = '9525a00eee0c1529be32058af001733b8276b6a1639a8e5ecfc4c198b02a236a';
// Bounded, non-sensitive refusal classes; the same tuple as run.py REFUSAL_CLASSES (#737).
export const refusalClasses = ['upstream_http_auth', 'upstream_http_5xx', 'upstream_http_4xx',
  'upstream_http_other', 'transport', 'timeout', 'tls', 'integrity', 'unknown'] as const;
type Identity = { revision: string; tree: string; architecture: string; remote: string; runner_sha256: string };
// Reviewed authenticated input locks (#840). A cached input is supplied only with its
// architecture's lock, so the cache can replace the snapshot read but never the inputs.
export const cachedInputLocks: Record<string, string> = {
  arm64: 'e59ed0151c570dc38e0f95bc75aac5fe3a8dbec66d8f31d086337d1379721e08',
  amd64: 'f907ee0d7b36590c7726dd6dbba0318cd3da2a8a77c96919de6c22b1ea811541' };
// Only an unavailable snapshot falls back. Integrity, TLS, 4xx and unlabelled refusals never do.
export const fallbackClasses = ['upstream_http_5xx', 'transport', 'timeout'] as const;

// A retry never includes a pin, preparation, build or evidence failure.
export function captureRefused(row: any, exit: number, id: Identity, captureProcess: any = null): boolean {
  const s = row?.stages;
  return exit === 2 && row?.schema === 'aelira-latexml-ci-outer-v3' &&
    row?.operator_origin === 'https://github.com/Aelira-AI/aelira-core.git' &&
    row.operator_ref === id.revision && row.operator_tree === id.tree &&
    row.source_kind === 'public' && row.remote_ref === id.remote && row.architecture === id.architecture &&
    row.captured_lock_sha256 === null && row.producer_status_sha256 === null &&
    row.failure_diagnostic?.state === 'not_run' && row.failure_diagnostic.record === null &&
    /^[0-9a-f]{64}$/.test(id.runner_sha256) &&
    row.selected_sources?.['runtime-security/latexml-native-ci/run.py']?.sha256 === id.runner_sha256 &&
    s && Object.keys(s).sort().join(',') === [...stages].sort().join(',') &&
    ['source-check', 'native-check'].every(n => s[n]?.state === 'executed' && s[n].exit === 0) &&
    s['input-capture']?.state === 'executed' &&
    ((s['input-capture'].exit === 2 && captureProcess === null) ||
      ([100, 123].includes(s['input-capture'].exit) &&
        s['input-capture'].exit === captureProcess?.docker_exit && aptDownloadRefused(captureProcess, id))) &&
    stages.slice(3).every(n => s[n]?.state === 'not_run' && s[n].exit === null);
}

// APT's original download status is separate from the wrapper's exception exit.
export function aptDownloadRefused(row: any, id: Identity): boolean {
  const s = row?.stages;
  const at = (name: string, state: string, exit: number | null) =>
    s?.[name] && Object.keys(s[name]).sort().join(',') === 'exit,state' &&
    s[name].state === state && s[name].exit === exit;
  const common =
    row?.operator_origin === 'https://github.com/Aelira-AI/aelira-core.git' &&
    row.operator_ref === id.revision && row.operator_tree === id.tree &&
    row.source_kind === 'public' && row.remote_ref === id.remote && row.architecture === id.architecture &&
    row.snapshot_id === '20261013T060000Z' && row.apt_sandbox_user === '_apt' && row.apt_uid === 42 &&
    row.keyring_sha256 === '80a36b0a6de2f69f49d2df75ef473ccde121e9e190b9ea01d20a4f63778d5c31' &&
    row.ca_package_sha256 === '6077d27c6b6f8b23590cb01ff877ed8c804a67a5442cc32b5a33da10d2bd0e90' &&
    row.ca_bundle_sha256 === '9481fcd95f41b221f02f14d896535fe500bec539bc563c4cdca1acee483a8bdd' &&
    JSON.stringify(row.capabilities) === '["CHOWN","DAC_OVERRIDE","FOWNER","SETUID","SETGID"]' &&
    s && Object.keys(s).sort().join(',') === 'download,restore,select,setup,update' && at('setup', 'executed', 0) &&
    at('select', 'not_run', null) && at('restore', 'not_run', null);
  if (!common) return false;
  // The frozen v2 positives retain their original contract. Production v3 cannot
  // accept a v2 process receipt from the new independently pinned runner.
  if (row.schema === 'aelira-latexml-capture-process-v2') return id.runner_sha256 !== runnerHash &&
    row.docker_exit === 100 &&
    ((at('update', 'executed', 100) && at('download', 'not_run', null)) ||
      (at('update', 'executed', 0) && at('download', 'executed', 100)));
  const status = (r: any, state: string, exit: number | null) => r &&
    Object.keys(r).sort().join(',') === 'exit,state' && r.state === state && r.exit === exit;
  if (row.schema !== 'aelira-latexml-capture-process-v3' || row.container_absent !== true ||
    row.download_workers !== 8 || !Array.isArray(row.downloads) ||
    !status(row.archive_check, 'not_run', null)) return false;
  if (row.docker_exit === 100 && row.downloads.length === 0 && row.download_plan_sha256 === null) {
    return (at('update', 'executed', 100) && at('download', 'not_run', null) && status(row.plan, 'not_run', null)) ||
      (at('update', 'executed', 0) && at('download', 'executed', 100) && status(row.plan, 'executed', 100));
  }
  if (row.docker_exit !== 123 || !at('update', 'executed', 0) || !at('download', 'executed', 123) ||
    !status(row.plan, 'executed', 0) || !/^[0-9a-f]{64}$/.test(row.download_plan_sha256) ||
    row.downloads.length < 1 || row.downloads.length > 1100) return false;
  let total = 0, failed = false;
  const names = new Set<string>();
  for (const item of row.downloads) {
    if (!item || Object.keys(item).sort().join(',') !== 'apt,file,result,sha256,size' ||
      typeof item.file !== 'string' || item.file.length > 200 ||
      !/^[A-Za-z0-9][A-Za-z0-9+._%~-]*\.deb$/.test(item.file) || names.has(item.file) ||
      !Number.isSafeInteger(item.size) || item.size < 1 || item.size > 200_000_000 ||
      !/^[0-9a-f]{64}$/.test(item.sha256) || ![0, 100].includes(item.apt?.exit) ||
      !status(item.apt, 'executed', item.apt.exit) || !status(item.result, 'executed', item.apt.exit)) return false;
    names.add(item.file); total += item.size; failed ||= item.apt.exit === 100;
  }
  return failed && total <= 1_000_000_000;
}

// The public class of one attempt. A success, or a failure after a completed capture,
// has no capture refusal to classify. Any other failure takes the runner's private
// class record only when it is exactly well formed; otherwise it is unknown.
export function attemptRefusalClass(exit: number, row: any, record: any): string | null {
  if (exit === 0) return null;
  const capture = row?.stages?.['input-capture'];
  if (capture && Object.keys(capture).sort().join(',') === 'exit,state' &&
    capture.state === 'executed' && capture.exit === 0) return null;
  if (record && typeof record === 'object' && !Array.isArray(record) &&
    Object.keys(record).sort().join(',') === 'class,schema' &&
    record.schema === 'aelira-latexml-capture-refusal-class-v1' &&
    (refusalClasses as readonly string[]).includes(record.class)) return record.class;
  return 'unknown';
}

// The cached input is read only after every snapshot attempt was a retryable refusal
// with an upstream availability class.
export function cacheFallbackEligible(attempts: any): boolean {
  return Array.isArray(attempts) && attempts.length === 3 && attempts.every((row: any, i: number) =>
    row?.attempt === i + 1 && row.source === 'snapshot' && row.exit === 2 && row.capture_refusal === true &&
    (fallbackClasses as readonly string[]).includes(row.refusal_class));
}

// The runner's own arguments with the snapshot capture replaced by the cached input.
export function cachedInputArgs(args: string[], input: string, lock: string): string[] {
  const at = args.indexOf('--capture-input');
  if (at < 0 || args.lastIndexOf('--capture-input') !== at || args.includes('--apt-input') ||
    !/^[0-9a-f]{64}$/.test(lock)) throw new Error('Capture arguments required');
  return [...args.slice(0, at), '--apt-input', input, '--apt-lock-sha256', lock, ...args.slice(at + 1)];
}

export function parseCaptureProcess(bytes: Uint8Array): any {
  const row = JSON.parse(Buffer.from(bytes).toString('utf8'));
  if (row === null || typeof row !== 'object' || Array.isArray(row)) throw new Error('Capture process record required');
  return row;
}

async function absent(path: string) {
  try { await lstat(path); throw new Error('New output required'); }
  catch (e: any) { if (e.code !== 'ENOENT') throw e; }
}
async function ownedDirectory(path: string) {
  try { const stat = await lstat(path); return stat.isDirectory() && stat.uid === process.getuid!(); }
  catch (e: any) { if (e.code === 'ENOENT') return false; throw e; }
}
async function regular(path: string) {
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW);
  try {
    const stat = await file.stat();
    if (!stat.isFile() || stat.nlink !== 1 || stat.size > 65_536 || stat.uid !== process.getuid!()) throw new Error('Receipt file refused');
    return await file.readFile();
  } finally { await file.close(); }
}

async function main() {
  if (process.platform !== 'linux' || process.getuid!() === 0 || Bun.version !== '1.3.14') throw new Error('Pinned nonroot native runner required');
  const args = process.argv.slice(2), values = new Map<string, string>(), runnerArgs: string[] = [];
  const allowed = new Set(['--operator-repo', '--operator-ref', '--operator-tree', '--source-kind',
    '--remote-ref', '--architecture', '--upstream-repo', '--scratch', '--out', '--cached-input']);
  // #1076: the trusted pull_request.head.sha is present only on pull_request events.
  const optional = new Set(['--trusted-head']);
  let capture = false;
  for (let i = 0; i < args.length; i++) {
    const key = args[i];
    if (key === '--capture-input' && !capture) { capture = true; runnerArgs.push(key); continue; }
    if ((!allowed.has(key) && !optional.has(key)) || values.has(key) || !args[i + 1] || args[i + 1].startsWith('--')) throw new Error('Fixed capture arguments required');
    values.set(key, args[++i]);
    // The cached input is the coordinator's own fallback; the runner never sees it.
    if (key !== '--cached-input') runnerArgs.push(key, args[i]);
  }
  if (!capture || values.size < allowed.size || values.size > allowed.size + 1 ||
    [...allowed].some(key => !values.has(key)) || values.get('--source-kind') !== 'public') throw new Error('Public capture required');
  const id: Identity = { revision: values.get('--operator-ref')!, tree: values.get('--operator-tree')!,
    architecture: values.get('--architecture')!, remote: values.get('--remote-ref')!, runner_sha256: runnerHash };
  if (!/^[0-9a-f]{40}$/.test(id.revision) || !/^[0-9a-f]{40}$/.test(id.tree) ||
    !['arm64', 'amd64'].includes(id.architecture) || !/^refs\/(heads\/[A-Za-z0-9._/-]+|pull\/[0-9]+\/merge)$/.test(id.remote)) throw new Error('Source identity refused');
  const trusted = values.get('--trusted-head');
  if (trusted !== undefined && !/^[0-9a-f]{40}$/.test(trusted)) throw new Error('Source identity refused');
  if (id.remote.startsWith('refs/pull/') && trusted === undefined) throw new Error('Trusted pull request head required');
  const temp = process.env.RUNNER_TEMP, repo = values.get('--operator-repo')!, scratch = values.get('--scratch')!, out = values.get('--out')!;
  const cached = values.get('--cached-input')!;
  if (!temp || resolve(temp) !== temp || await realpath(temp) !== temp ||
    repo !== process.env.GITHUB_WORKSPACE || process.env.GITHUB_REPOSITORY !== 'Aelira-AI/aelira-core' ||
    id.revision !== process.env.GITHUB_SHA || id.remote !== process.env.GITHUB_REF ||
    scratch !== join(temp, 'latexml-native-private') || out !== join(temp, 'latexml-native-validated') ||
    cached !== join(temp, 'latexml-apt-input') || dirname(scratch) !== temp) throw new Error('Workflow paths refused');
  await absent(scratch); await absent(out);
  const runner = join(repo, 'runtime-security/latexml-native-ci/run.py');
  if (createHash('sha256').update(await regular(runner)).digest('hex') !== runnerHash) throw new Error('Reviewed runner required');
  const receiptPath = join(temp, 'latexml-capture-attempts.json'); await absent(receiptPath);
  const receipt: any = { schema: 'aelira-latexml-capture-attempts-v5', ...id,
    coordinator_sha256: createHash('sha256').update(await readFile(import.meta.path)).digest('hex'),
    runner_sha256: runnerHash, status: 'fail', cache_fallback: 'not_used', attempts: [] };
  const runAttempt = async (attempt: number, source: string, argv: string[]) => {
    const log = await open(join(temp, `latexml-native-runner-attempt-${attempt}.log`), constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | constants.O_NOFOLLOW, 0o600);
    let exit: number;
    try {
      exit = await new Promise<number>((accept, reject) => {
        const child = spawn('/usr/bin/python3', ['-B', runner, ...argv], {
          env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' }, stdio: ['ignore', log.fd, log.fd] });
        child.once('error', reject); child.once('exit', (code, signal) => accept(signal || code === null ? 1 : code));
      });
    } finally { await log.close(); }
    let row: any = null, outerHash: string | null = null, captureProcess: any = null, captureHash: string | null = null;
    try { const bytes = await regular(join(scratch, 'outer.json')); outerHash = createHash('sha256').update(bytes).digest('hex'); row = JSON.parse(bytes.toString('utf8')); } catch {}
    try { const bytes = await regular(join(scratch, 'capture-process.json')); captureHash = createHash('sha256').update(bytes).digest('hex'); captureProcess = parseCaptureProcess(bytes); }
    catch (e: any) { if (e.code !== 'ENOENT') captureProcess = {}; }
    let record: any = null;
    try { record = JSON.parse((await regular(join(scratch, 'capture-refusal-class.json'))).toString('utf8')); } catch {}
    // A cached-input attempt is the last one, so it is never a retryable capture refusal.
    const eligible = source === 'snapshot' && captureRefused(row, exit, id, captureProcess);
    receipt.attempts.push({ attempt, source, exit, outer_sha256: outerHash, capture_process_sha256: captureHash,
      capture_refusal: eligible, refusal_class: attemptRefusalClass(exit, row, record) });
    receipt.status = exit === 0 ? 'complete' : 'fail';
    await writeFile(receiptPath, JSON.stringify(receipt) + '\n', { flag: attempt === 1 ? 'wx' : 'w', mode: 0o644 });
    process.exitCode = exit;
    return eligible;
  };
  // Preserve the entire failed capture, then start with a new empty scratch.
  const preserve = async (attempt: number) => {
    const preserved = `${scratch}-capture-refusal-${attempt}`; await absent(preserved); await absent(out);
    await rename(scratch, preserved);
  };
  for (let attempt = 1; attempt <= 3; attempt++) {
    const eligible = await runAttempt(attempt, 'snapshot', runnerArgs);
    if (process.exitCode === 0 || !eligible || attempt === 3) break;
    await preserve(attempt);
    await Bun.sleep(attempt * 30_000);
  }
  if (process.exitCode === 0 || !cacheFallbackEligible(receipt.attempts)) return;
  if (!await ownedDirectory(cached)) {
    receipt.cache_fallback = 'unavailable';
    await writeFile(receiptPath, JSON.stringify(receipt) + '\n', { flag: 'w', mode: 0o644 });
    return;
  }
  // The runner and the pinned caller re-authenticate every cached file against the lock.
  receipt.cache_fallback = 'used';
  await preserve(3);
  await runAttempt(4, 'cache', cachedInputArgs(runnerArgs, cached, cachedInputLocks[id.architecture]));
}
if (import.meta.main) await main().catch(() => { console.error('Native capture coordinator refused'); process.exitCode = 1; });
