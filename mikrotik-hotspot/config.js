/* ═══════════════════════════════════════════════════════════════════════
   EDIT THIS FILE — and only this one.

   Every page in this folder reads its settings from here. They each carried
   their own copy before, which meant four places to keep in step by hand and
   nothing to notice when they drifted apart.

   Upload the whole folder to the router's hotspot directory:
       /files  →  drag the folder in, or  ftp  to hotspot/
   ═══════════════════════════════════════════════════════════════════════ */

/* Your backend, with no trailing slash. */
var API_BASE = 'https://your-backend.com/api';

/* Your operator token, from Admin → Settings → your account.

   This is what tells the backend whose portal this is. A device MAC is only
   unique within one operator, so without it the backend cannot tell whose
   subscriber is connecting and refuses rather than guessing.

   It is also where your business name, packages and support numbers come
   from — change them in your settings and these pages follow. Nothing about
   your branding is edited here. */
var TENANT_TOKEN = 'YOUR-OPERATOR-TOKEN';

/* This router's token, from Admin → Routers → the row for this box.

   THIS ONE IS DIFFERENT ON EVERY ROUTER. The operator token above is the
   same on all of them; this is not, and copying a whole config.js from one
   router to another without changing it is the mistake to watch for.

   It answers "which of this operator's routers is the subscriber standing
   at". Without it the backend has only the operator token to go on and must
   guess — and on a hotspot estate every router ties on load, so the guess is
   arbitrary. A subscriber at one site gets their connection built at another
   and pays for internet that cannot reach them.

   It is also what lets a subscriber move between an operator's sites: their
   code presented here re-homes them here, so a valid subscription keeps
   working across the whole estate.

   Safe to leave as-is on a single-router operator, and safe to leave as-is
   while you roll this out — a portal that does not send it behaves exactly
   as it did before. */
var ROUTER_TOKEN = 'YOUR-ROUTER-TOKEN';

/* ═══════════════════════════════════════════════════════════════════════ */

/**
 * Put the operator's name on a page.
 *
 * These files sit on a router and cannot know whose they are without asking.
 * They used to carry a name hardcoded — one operator's business, in a template
 * every operator deploys — and after that was removed they carried nothing,
 * which left a subscriber looking at the billing platform's branding instead
 * of the provider they actually pay.
 *
 * Quiet on failure: a page that cannot reach the backend still shows a session
 * and still works, and a missing name is not worth an error over.
 */
function loadProviderName(onName) {
  if (!API_BASE || API_BASE.indexOf('your-backend') !== -1) { return; }

  var xhr = new XMLHttpRequest();
  xhr.open('GET', API_BASE + '/hotspot/provider/?t=' + encodeURIComponent(TENANT_TOKEN), true);
  xhr.timeout = 8000;
  xhr.onload = function () {
    if (xhr.status !== 200) { return; }
    try {
      var data = JSON.parse(xhr.responseText);
      if (data && data.provider) { onName(data.provider, data.support_phones || []); }
    } catch (e) { /* nothing worth saying */ }
  };
  xhr.onerror = xhr.ontimeout = function () { /* nothing worth saying */ };
  xhr.send();
}

/**
 * Write a name into an element and the tab title, as text.
 *
 * An operator types their own business name, and these pages have no framework
 * escaping anything.
 */
function applyProviderName(elementId, name) {
  var el = document.getElementById(elementId);
  if (el) { el.textContent = name; }
  document.title = name;
}


/* ═══════════════════════════════════════════════════════════════════════
   LANGUAGE

   English only was a decision nobody made — the first person to write a
   string chose, and every string after followed. For most of the people
   standing at a hotspot in this market, Swahili is the language they read
   without effort.

   The choice sticks, because somebody who switched once should not switch
   again on every page.
   ═══════════════════════════════════════════════════════════════════════ */

var STRINGS = {
  en: {
    'brand.tagline':    'Fast, reliable internet access',
    'code.placeholder': 'Code or M-Pesa message',
    'code.connect':     'Connect',
    'code.hint':        "Already paid? Paste the whole M-Pesa message — we'll find it.",
    'code.empty':       'Paste your M-Pesa message, or enter your code.',
    'code.checking':    'Connecting you now…',
    'code.nomatch':     "We couldn't match that. Check you pasted the whole message.",
    'packages.title':   'Buy a package',
    // The badge on the one package the operator has chosen to put at the top.
    // Deliberately not "Best value" or "Most popular" -- the operator picks it
    // for their own reasons, and a claim the system cannot verify is one a
    // customer can catch out.
    'pkg.featured':     'Featured',
    // Shown when an operator taps Buy or Connect on the preview in their own
    // console. Both actions are real -- one charges a phone, the other spends
    // a voucher -- so the preview refuses them and says why.
    'preview.blocked':  'This is a preview. Buying and connecting are switched off here.',
    'packages.loading': 'Loading packages…',
    'packages.none':    'No packages are on sale right now. Please ask at the counter.',
    'packages.failed':  "Couldn't load the packages. ",
    'packages.retry':   'Try again',
    'buy':              'Buy',
    'pay.label':        'Your M-Pesa number',
    'pay.submit':       'Submit',
    'pay.note':         'You will get a prompt on this number. Approve it to get online.',
    'pay.badnumber':    'That does not look like a Safaricom number.',
    // Buying for a television. A smart TV usually cannot open this page
    // at all, so the set's address is typed here on the phone instead and
    // the voucher binds straight to it.
    'tv.toggle':        'Buying for a TV?',
    'tv.label':         "TV's device address (MAC)",
    // NOT the sticker. 95% of devices on this estate present a randomised
    // address, so the burned-in one on the back of the set is not what the
    // router sees. The address in use only exists once the TV has joined this
    // network, which is why the instruction is in that order.
    'tv.note':          'First connect the TV to this WiFi (it will say no internet '
                        + '— that is fine). Then on the TV: Settings → Network '
                        + '→ Status, and copy the Wi‑Fi MAC shown there. '
                        + 'Do not use the sticker on the back.',
    'tv.badmac':        'That address needs twelve characters, like AA:BB:CC:DD:EE:FF.',
    'tv.done':          'Paid. Your TV is connected — switch it on and join the WiFi.',
    'pay.sending':      'Sending the prompt…',
    'pay.approve':      'Check your phone and approve the M-Pesa prompt.',
    'pay.paid':         'Paid. Connecting you now…',
    'pay.expired':      'No payment received. The prompt may have expired — you have not been charged.',
    'pay.lost':         'We lost track of that payment. Please try again.',
    'pay.failed':       'Could not start the payment. Please try again.',
    'wait.checking':    'Checking your code…',
    'wait.connecting':  'Connecting you…',
    'wait.preparing':   'Setting up your connection…',
    'wait.connected':   'Connected',
    'support.title':    'Need help?',
    'terms.before':     'By connecting you agree to the ',
    'terms.link':       'terms of service',
    'connected.title':  "You're connected",
    'connected.sub':    'Your session is active. Enjoy the internet.',
    'connected.code':   'Your access code',
    'connected.copy':   'Copy',
    'connected.copied': 'Copied',
    'connected.hint':   'Write this down. It reconnects this phone until your time runs out — no need to pay again.',
    'connected.session':'Session',
    'connected.status': 'Status',
    'connected.online': 'Online',
    'connected.package':'Package',
    'connected.left':   'Time left',
    'connected.ip':     'IP address',
    'connected.device': 'Device',
    'connected.used':   'Data used',
    'connected.browse': 'Start browsing',
    'connected.logout': 'Disconnect',
    'connected.details':'Session details',
    'unlimited':        'unlimited',
  },
  sw: {
    'brand.tagline':    'Intaneti ya haraka na ya kutegemewa',
    'code.placeholder': 'Msimbo au ujumbe wa M-Pesa',
    'code.connect':     'Unganisha',
    'code.hint':        'Umeshalipa? Bandika ujumbe mzima wa M-Pesa — tutaupata msimbo.',
    'code.empty':       'Bandika ujumbe wako wa M-Pesa, au weka msimbo wako.',
    'code.checking':    'Tunakuunganisha sasa…',
    'code.nomatch':     'Hatukuweza kuupata. Hakikisha umebandika ujumbe mzima.',
    'packages.title':   'Nunua kifurushi',
    'pkg.featured':     'Maalum',
    'preview.blocked':  'Hii ni onyesho tu. Kununua na kuunganisha kumezimwa hapa.',
    'packages.loading': 'Inapakia vifurushi…',
    'packages.none':    'Hakuna vifurushi kwa sasa. Tafadhali uliza kaunta.',
    'packages.failed':  'Imeshindwa kupakia vifurushi. ',
    'packages.retry':   'Jaribu tena',
    'buy':              'Nunua',
    'pay.label':        'Nambari yako ya M-Pesa',
    'pay.submit':       'Tuma',
    'pay.note':         'Utapokea ujumbe kwenye nambari hii. Ikubali ili uunganishwe.',
    'pay.badnumber':    'Hii haionekani kuwa nambari sahihi.',
    'tv.toggle':        'Unanunulia TV?',
    'tv.label':         'Anwani ya TV (MAC)',
    'tv.note':          'Kwanza unganisha TV kwenye WiFi hii (itasema hakuna intaneti '
                        + '— ni sawa). Kisha kwenye TV: Settings → Network '
                        + '→ Status, nakili Wi‑Fi MAC inayoonyeshwa hapo. '
                        + 'Usitumie kibandiko nyuma ya TV.',
    'tv.badmac':        'Anwani inahitaji herufi kumi na mbili, kama AA:BB:CC:DD:EE:FF.',
    'tv.done':          'Imelipwa. TV yako imeunganishwa — iwashe na uunganishe WiFi.',
    'pay.sending':      'Inatuma ombi…',
    'pay.approve':      'Angalia simu yako na ukubali ombi la M-Pesa.',
    'pay.paid':         'Imelipwa. Tunakuunganisha sasa…',
    'pay.expired':      'Hakuna malipo yaliyopokelewa. Ombi huenda limeisha — hujakatwa pesa.',
    'pay.lost':         'Tumeshindwa kufuatilia malipo hayo. Tafadhali jaribu tena.',
    'pay.failed':       'Imeshindwa kuanzisha malipo. Tafadhali jaribu tena.',
    'wait.checking':    'Tunakagua msimbo wako…',
    'wait.connecting':  'Tunakuunganisha…',
    'wait.preparing':   'Tunaandaa muunganisho wako…',
    'wait.connected':   'Umeunganishwa',
    'support.title':    'Unahitaji msaada?',
    'terms.before':     'Kwa kuunganisha unakubali ',
    'terms.link':       'masharti ya huduma',
    'connected.title':  'Umeunganishwa',
    'connected.sub':    'Kipindi chako kinaendelea. Furahia intaneti.',
    'connected.code':   'Msimbo wako',
    'connected.copy':   'Nakili',
    'connected.copied': 'Imenakiliwa',
    'connected.hint':   'Andika msimbo huu. Utakuunganisha tena kwa simu hii hadi muda wako uishe — bila kulipa tena.',
    'connected.session':'Kipindi',
    'connected.status': 'Hali',
    'connected.online': 'Mtandaoni',
    'connected.package':'Kifurushi',
    'connected.left':   'Muda uliobaki',
    'connected.ip':     'Anwani ya IP',
    'connected.device': 'Kifaa',
    'connected.used':   'Data iliyotumika',
    'connected.browse': 'Anza kuvinjari',
    'connected.logout': 'Ondoka',
    'connected.details':'Maelezo ya kipindi',
    'unlimited':        'bila kikomo',
  }
};

var LANG = (function () {
  try {
    var saved = window.localStorage.getItem('portal_lang');
    if (saved && STRINGS[saved]) { return saved; }
  } catch (e) { /* a captive browser may refuse storage */ }
  // What the phone is already set to, if we speak it.
  var nav = (navigator.language || 'en').slice(0, 2).toLowerCase();
  return STRINGS[nav] ? nav : 'en';
})();

function t(key) {
  return (STRINGS[LANG] && STRINGS[LANG][key]) || STRINGS.en[key] || key;
}

/** Replace the text of anything carrying a data-i18n key. */
function applyLanguage() {
  var nodes = document.querySelectorAll('[data-i18n]');
  for (var i = 0; i < nodes.length; i++) {
    nodes[i].textContent = t(nodes[i].getAttribute('data-i18n'));
  }
  var holders = document.querySelectorAll('[data-i18n-placeholder]');
  for (var j = 0; j < holders.length; j++) {
    holders[j].placeholder = t(holders[j].getAttribute('data-i18n-placeholder'));
  }
  document.documentElement.setAttribute('lang', LANG);
}

function setLanguage(lang) {
  if (!STRINGS[lang]) { return; }
  LANG = lang;
  try { window.localStorage.setItem('portal_lang', lang); } catch (e) { /* fine */ }
  applyLanguage();
  var toggle = document.getElementById('langToggle');
  if (toggle) { toggle.textContent = lang === 'en' ? 'Kiswahili' : 'English'; }
}

/** Wire the toggle and paint the page in whichever language was chosen. */
function initLanguage() {
  var toggle = document.getElementById('langToggle');
  if (toggle) {
    toggle.textContent = LANG === 'en' ? 'Kiswahili' : 'English';
    toggle.addEventListener('click', function () {
      setLanguage(LANG === 'en' ? 'sw' : 'en');
    });
  }
  applyLanguage();
}

/* ═══════════════════════════════════════════════════════════════════════
   DEVICE TOKEN

   Proof that this phone belongs to the account, rather than merely knowing
   a MAC address. The backend hands one back when a code is redeemed or a
   router lets a bound device back on, and asks for it before returning the
   access code from /hotspot/status/ — because everyone else's MAC on a
   shared hotspot is a scanner app away, and the endpoint cannot tell who
   is really calling.

   Kept per MAC: a phone that changes address, or a laptop that has been on
   two accounts, should not present the wrong one. Storage can be refused
   (private browsing, a locked-down WebView), and that is survivable — the
   page then shows the package and time left without the code.
   ═══════════════════════════════════════════════════════════════════════ */

function deviceTokenKey(mac) {
  return 'portal_dt_' + String(mac || '').toUpperCase();
}

function saveDeviceToken(mac, token) {
  if (!mac || !token) { return; }
  try { window.localStorage.setItem(deviceTokenKey(mac), token); } catch (e) { /* fine */ }
}

function loadDeviceToken(mac) {
  if (!mac) { return ''; }
  try { return window.localStorage.getItem(deviceTokenKey(mac)) || ''; } catch (e) { return ''; }
}

/* Every token this browser holds for an address other than `mac`, as
   [{mac, dt}]. A phone on a private WiFi address gets a different address
   per network name, and some change it over time; to the server the phone
   that comes back is a stranger. These prove it is not: only the browser
   that redeemed on an address holds that address's token, so the server can
   move the phone's place to its new address instead of refusing it as
   "connected on another device". */
function deviceProofs(mac) {
  var out = [];
  var self = deviceTokenKey(mac);
  try {
    var store = window.localStorage;
    for (var i = 0; i < store.length && out.length < 16; i++) {
      var key = store.key(i);
      if (!key || key.indexOf('portal_dt_') !== 0 || key === self) { continue; }
      var token = store.getItem(key);
      if (token) { out.push({ mac: key.slice(10), dt: token }); }
    }
  } catch (e) { /* storage refused: no proof, the ordinary rules apply */ }
  return out;
}

/** Bytes as something a person reads. */
function humanBytes(bytes) {
  var n = Number(bytes) || 0;
  if (n >= 1024 * 1024 * 1024) { return (n / 1073741824).toFixed(2) + ' GB'; }
  if (n >= 1024 * 1024) { return (n / 1048576).toFixed(1) + ' MB'; }
  return Math.round(n / 1024) + ' KB';
}
