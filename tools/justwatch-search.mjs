// Searches JustWatch's (unofficial, keyless) GraphQL API the way the daemon will,
// and prints each title with its offers and LG webOS launch commands.
//   node tools/justwatch-search.mjs "stranger things" [country] [outfile.json]
import fs from 'node:fs';
const [q, country = 'US', out] = process.argv.slice(2);
const QUERY = `query Search($country: Country!, $language: Language!, $first: Int!, $filter: TitleFilter) {
  popularTitles(country: $country, first: $first, filter: $filter, sortBy: POPULAR) {
    edges { node {
      id objectType
      content(country: $country, language: $language) { title originalReleaseYear posterUrl fullPath }
      offers(country: $country, platform: WEB) {
        monetizationType presentationType
        package { packageId technicalName clearName icon }
        standardWebURL
        dl: deeplinkURL(platform: WEBOS)
      }
    } }
  }
}`;
const t0 = Date.now();
const res = await fetch('https://apis.justwatch.com/graphql', {
  method: 'POST',
  headers: { 'content-type': 'application/json' },
  body: JSON.stringify({ operationName: 'Search', query: QUERY, variables: { country, language: 'en', first: 5, filter: { searchQuery: q } } }),
});
const json = await res.json();
console.log(`HTTP ${res.status} in ${Date.now() - t0} ms`);
if (out) fs.writeFileSync(out, JSON.stringify(json, null, 2));
if (json.errors) console.log('errors:', JSON.stringify(json.errors).slice(0, 600));
for (const e of json.data?.popularTitles?.edges || []) {
  const n = e.node, c = n.content || {};
  console.log(`\n${c.title} (${c.originalReleaseYear}) [${n.objectType}] poster=${c.posterUrl ? 'yes' : 'no'}`);
  const seen = new Set();
  for (const o of n.offers || []) {
    const key = o.package.technicalName + o.monetizationType;
    if (seen.has(key)) continue; seen.add(key);
    console.log(`   ${o.monetizationType.padEnd(9)} ${o.package.clearName.padEnd(28)} ${o.dl ? o.dl.replace(/\s+/g, '').slice(0, 110) : '(no webOS link) ' + (o.standardWebURL || '').slice(0, 60)}`);
  }
}
