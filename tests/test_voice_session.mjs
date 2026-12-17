// Slow-speech voice session, checked against the shipped page.
//
// The owner speaks slowly, with pauses. Chrome ends recognition on a pause
// even with continuous=true, and the old code treated onend as "done" and
// threw away interim text -- the sentence vanished and no reply ever came.
// The session must accumulate finals + interim across restarts and only send
// after a long silence, exactly once.
import { readFileSync } from 'fs';
const html = readFileSync(new URL('../server/ui.next.html', import.meta.url), 'utf8');
const m = html.match(/var SILENCE_SEND_MS[\s\S]*?window\.__VoiceSession = makeVoiceSession;/);
if (!m) { console.log('FAIL: voice session not found in the page'); process.exit(1); }
eval(m[0].replaceAll('window.', 'globalThis.'));
const make = globalThis.__VoiceSession;

let failed = 0;
function ok(cond, label) {
  console.log((cond ? 'ok: ' : 'FAIL: ') + label);
  if (!cond) failed++;
}

let s = make(); s.startedAt = 0;
s.addResult('battery', false, 1000);
ok(s.text() === 'battery', 'interim kept');
ok(!s.shouldSend(3000), 'no send during short pause');
s.addResult('battery kitni', true, 4000);
s.addResult('hai', false, 7000);            // interim only, after a restart
ok(s.text() === 'battery kitni hai', 'final + interim accumulate');
ok(!s.shouldSend(10000), 'no send before 4.5s silence');
ok(s.shouldSend(11600), 'send after 4.5s silence');
s.sent = true;
ok(!s.shouldSend(20000), 'no double send');

let s2 = make(); s2.startedAt = 0;
ok(s2.gaveUp(21000), 'give up after 20s of no speech');
ok(!s2.gaveUp(10000), 'not gave up early');

// Dedupe: restarts re-hear the tail; finals repeat interims. The box used
// to fill with the same sentence twice and then sit there stale.
let s3 = make(); s3.startedAt = 0;
s3.addResult('ही बैटरी कितनी है', true, 1000);
s3.addResult('ही बैटरी कितनी है', true, 3000);       // exact re-hear
ok(s3.text() === 'ही बैटरी कितनी है', 'exact duplicate final dropped');
s3.addResult('कितनी है ये मुझे बताओ', false, 5000);  // overlap interim
ok(s3.text() === 'ही बैटरी कितनी है ये मुझे बताओ', 'overlap merged, not doubled');
let s4 = make(); s4.startedAt = 0;
s4.addResult('battery kitni', true, 1000);
s4.addResult('battery kitni hai', false, 2000);
ok(s4.text() === 'battery kitni hai', 'interim extending final merged');

console.log(failed ? failed + ' failed' : 'voice session: all pass');
process.exit(failed ? 1 : 0);
