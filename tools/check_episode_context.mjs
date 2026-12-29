// Optional developer checks. Node built-ins only, no media, no playback.
// Evaluate the same controller that ships inside the local HTML page.
import fs from "node:fs";
import vm from "node:vm";
import assert from "node:assert/strict";

const src = fs.readFileSync(new URL("./studio_episode_view.py", import.meta.url), "utf8");
const script = src.split('SCRIPT = r"""')[1].split('"""')[0];
const ctx = vm.createContext({el: () => null, data: {checks: []}});
vm.runInContext('"use strict";\n' + script, ctx, {timeout: 3000});
const {episodeMatch: match, episodeIndex: index, parseEpisode: parse} = ctx;
const cue = (text, start = 2, end = 6) => ({text, start, end});
const zh = "清晨我们从山脚出发走过了结冰的小河";
const en = "We'll take the river path tomorrow if it doesn't rain again";
const anchor = [cue(zh), cue(en)];
const rows = parse("1\r\n00:00:21,000 --> 00:00:27,000\r\n" + en + "\r\n" +
                  "\r\n2\r\n01:03:44,000 --> 01:03:49,000\r\n" + zh);
const west = index([rows[0]]);
const east = index([rows[1]]);
assert.equal(match(west, anchor, 6, true, 0), 0);
assert.equal(match(east, anchor, 2, false, 12), 0);
assert.equal(match(index(rows), anchor, 6, true, 0), null, "languages disagree");
assert.equal(match(index([...rows, cue(en, 4000, 4006)]), [cue(en)], 6, true, 0), null, "repeated");
assert.equal(match(west, [cue(en)], 6, true, 4), null, "adjacent cut");
assert.equal(match(west, [cue(en)], 11, true, 0), null, "too far from cut");
assert.equal(match(west, [cue("the river path tomorrow if")], 6, true, 0), null, "one phrase");
const digits = [cue("1 2 3 4 5 6 7 8 9 10 11")];
assert.equal(match(index(digits), digits, 6, true, 0), null, "numbers alone");
const two = [cue("we'll take the river path", 0, 3), cue("tomorrow if it doesn't rain again", 4, 6)];
assert.equal(match(index(two), [cue(en)], 6, true, 0), 1, "different line breaks");
const shuffled = [cue(two[1].text, 0, 2), cue(two[0].text, 3, 6)];
assert.equal(match(index(shuffled), [cue(en)], 6, true, 0), null, "out of order");
for (const bad of ["", "1\nnot a time\nHi", "10:00:00,000 --> 00:01:01,000\nBody",
    "00:61:00,000 --> 01:01:01,000\nBody", "00:00:00,000 --> 00:00:00,000\nBody",
    "00:00:00,000 --> 00:00:02,000\n\u0000", " ".repeat(2100000)]) assert.throws(() => parse(bad));
assert.throws(() => index([cue("a".repeat(97))]));
console.log("Episode transcript checks passed.");
