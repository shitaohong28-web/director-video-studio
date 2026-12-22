// Keep Orkas' edit implementation unchanged. Windows AppContainer can deny
// Node's anonymous-pipe creation inside spawn, before Node's timeout can run.
// The existing CLI receives the same captured text after child exit via local
// files; real media and all subprocesses remain in the same zero-capability token.
import childProcess from 'node:child_process';
import { syncBuiltinESMExports } from 'node:module';
import { openSync, closeSync, readFileSync, unlinkSync, statSync } from 'node:fs';
import { join, basename } from 'node:path';
import { tmpdir } from 'node:os';
import { randomUUID } from 'node:crypto';
import { PassThrough } from 'node:stream';

const originalSpawn = childProcess.spawn;
childProcess.spawn = function(file, args, options = {}) {
  const name = basename(String(file)).toLowerCase();
  const stdio = options.stdio ?? ['pipe', 'pipe', 'pipe'];
  if (!['ffmpeg.exe', 'ffprobe.exe', 'ffmpeg', 'ffprobe'].includes(name) ||
      !Array.isArray(stdio) || stdio[1] !== 'pipe' || stdio[2] !== 'pipe') {
    return originalSpawn.call(this, file, args, options);
  }
  const files = ['out', 'err'].map(s => join(tmpdir(), `ovs-local-${randomUUID()}.${s}`));
  const handles = files.map(p => openSync(p, 'wx'));
  let child;
  try {
    child = originalSpawn.call(this, file, args, {...options, stdio: [stdio[0], ...handles]});
  } finally {
    for (const fd of handles) closeSync(fd);
  }
  const stdout = new PassThrough();
  const stderr = new PassThrough();
  child.stdout = stdout;
  child.stderr = stderr;
  child.stdio[1] = stdout;
  child.stdio[2] = stderr;
  let flushed = false;
  const flush = () => {
    if (flushed) return;
    flushed = true;
    try {
      for (const [i, stream] of [stdout, stderr].entries()) {
        if (statSync(files[i]).size > 64 * 1024 * 1024) {
          throw new Error('Local Orkas text capture exceeded 64 MiB');
        }
        stream.end(readFileSync(files[i]));
      }
    } catch (error) {
      child.emit('error', error);
    } finally {
      for (const path of files) { try { unlinkSync(path); } catch {} }
    }
  };
  child.prependOnceListener('exit', flush);
  child.once('error', flush);
  return child;
};
syncBuiltinESMExports();
