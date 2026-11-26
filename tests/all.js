// ClaimDeskAi site checks. Node only, no dependencies: node tests/all.js
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const PAGES = ['index.html', 'pages/privacy.html', 'pages/terms.html'];
let passed = 0;
const failures = [];
const ok = (cond, msg) => { if (cond) passed++; else failures.push(msg); };
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');
const hasText = (html, text) => html.includes(text);

const attrValues = (html, re) => [...html.matchAll(re)].map((m) => m[1]);
const isLocal = (v) => v && !/^(https?:|mailto:|tel:|data:|#)/.test(v);
const splitHash = (v) => v.split('#')[0];

for (const page of PAGES) {
  const html = read(page);
  const dir = path.dirname(page);
  ok(/<html lang="en">/.test(html), page + ': html lang missing');
  ok(/<title>[^<]{5,}<\/title>/.test(html), page + ': title missing');
  ok(/<link rel="icon" href="data:image\/svg\+xml/.test(html), page + ': inline SVG favicon missing');
  ok((html.match(/<h1[\s>]/g) || []).length === 1, page + ': needs exactly one h1');
  ok(!/<style[\s>]/i.test(html), page + ': inline <style> is not allowed');
  ok(!/<script[^>]+src=/i.test(html), page + ': external script is not allowed');
  ok(!/<link[^>]+href="https?:/i.test(html), page + ': external stylesheet or font is not allowed');
  ok(!/[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}]/u.test(html), page + ': emoji found');
  ok(/href="[^"]*pages\/privacy\.html"|href="privacy\.html"/.test(html), page + ': Privacy Policy link missing');
  ok(/href="[^"]*pages\/terms\.html"|href="terms\.html"/.test(html), page + ': Terms link missing');
  ok(/class="legal"/.test(html) && /Privacy Policy<\/a>/.test(html), page + ': footer legal links missing');
  const refs = [...attrValues(html, /\s(?:href|src)="([^"]+)"/g)].filter(isLocal);
  for (const ref of refs) {
    const target = path.join(ROOT, dir, decodeURI(splitHash(ref)));
    ok(fs.existsSync(target), page + ': broken local link ' + ref);
  }
  const ids = [...html.matchAll(/\sid="([^"]+)"/g)].map((m) => m[1]);
  const useRefs = [...attrValues(html, /<use href="#([^"]+)"/g)];
  for (const u of useRefs) ok(ids.includes(u) || html.includes('id="' + u + '"'), page + ': <use> target missing ' + u);
}

const css = read('css/styles.css');
ok(css.includes('--ground') && css.includes('prefers-color-scheme: dark'), 'styles.css: dark-mode tokens missing');
ok(css.includes('prefers-reduced-motion'), 'styles.css: reduced motion rule missing');
ok(!/transition:\s*all/.test(css), 'styles.css: transition: all is banned');
ok(/@media \(hover: hover\)/.test(css), 'styles.css: hover rules must sit inside hover media query');

const index = read('index.html');
ok(index.includes('href="https://www.youtube.com/@claimdeskai"'), 'index: YouTube channel link missing');
ok(index.includes('YouTube channel'), 'index: YouTube channel text missing');
ok(index.includes('<use href="#i-yt"/>') && index.includes('#FF0000'), 'index: YouTube glyph in #FF0000 missing');
ok(index.includes('How publishing works'), 'index: How publishing works section missing');
ok(index.includes('Upload script source'), 'index: Upload script source section missing');
ok(index.includes('href="tools/reels_publish.py"') && index.includes('href="tools/reels_dm.py"'), 'index: script links missing');
ok(index.includes('claimdeskai@gmail.com'), 'index: contact email missing');
ok(!/\d[\d,.]*\s?%|\b\d+\+\s/.test(index.replace(/<[^>]+>/g, ' ')), 'index: invented stat found');

const privacy = read('pages/privacy.html');
const privacyNeeds = [
  'YouTube API Services',
  'https://www.youtube.com/t/terms',
  'http://www.google.com/policies/privacy',
  'https://security.google.com/settings/security/permissions',
  'claimdeskai@gmail.com',
  'Effective date: 2026-11-26',
  'How long data is kept',
  'How to delete data',
  'Data is kept until the owner revokes',
];
for (const n of privacyNeeds) ok(hasText(privacy, n), 'privacy: missing "' + n + '"');

const terms = read('pages/terms.html');
const termsNeeds = [
  'Users of the app agree to be bound by the',
  'https://www.youtube.com/t/terms',
  'Personal use',
  'No warranty',
  'claimdeskai@gmail.com',
];
for (const n of termsNeeds) ok(hasText(terms, n), 'terms: missing "' + n + '"');

for (const f of ['tools/reels_publish.py', 'tools/reels_dm.py']) {
  ok(fs.existsSync(path.join(ROOT, f)), f + ' missing');
}

const total = passed + failures.length;
if (failures.length) {
  for (const f of failures) console.log('FAIL: ' + f);
  console.log('FAILED ' + failures.length + ' of ' + total);
  process.exitCode = 1;
} else {
  console.log('ALL PASS - ' + passed + ' passed');
}
