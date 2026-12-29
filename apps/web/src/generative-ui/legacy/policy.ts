import { CONTINUE_ASKING_MAX_CHARS } from "../continue-asking";
// Adapter-owned policy for the free view (HtmlView override). Nothing here is
// imported from upstream: the pinned library URL allowlist, strict CSP, SRI
// metadata, Trusted Types policy and injected guard scripts live in the adapter
// so upstream allowlist changes cannot widen what a free view may load.

export const FREE_VIEW_COMPONENT = "HtmlView";
export const FREE_VIEW_MIN_HEIGHT = 80;
export const FREE_VIEW_MAX_HEIGHT = 2400;
export const FREE_VIEW_DEFAULT_HEIGHT = 360;
export const FREE_VIEW_BORDER = 2;
export const FREE_VIEW_TITLE_DEFAULT = "自由视图";
export const FREE_VIEW_PLACEHOLDER = "正在准备自由视图…";
export const FREE_VIEW_POLICY_NAME = "sextans-free-view";
export const FREE_VIEW_GUARD_SCRIPT_ID = "sextans-free-view-guard";
export const FREE_VIEW_DATA_GLOBAL = "__SEXTANS_DATA__";
export const FREE_VIEW_TRUST_GLOBAL = "__SEXTANS_TRUST__";
export const FREE_VIEW_CONTINUE_HELPER = "__SEXTANS_CONTINUE_ASKING__";
export const FREE_VIEW_HEIGHT_MESSAGE = "sextans-free-view-height";
export const FREE_VIEW_MEASURE_MESSAGE = "sextans-free-view-measure";
export const FREE_VIEW_SCHEME_MESSAGE = "sextans-free-view-scheme";
export const FREE_VIEW_CONTINUE_MESSAGE = "sextans-free-view-continue-asking";
export const FREE_VIEW_CONTINUE_MAX_CHARS = CONTINUE_ASKING_MAX_CHARS;

export interface PinnedLibraryAsset {
  host: string;
  url: string;
  integrity: string;
}

/** The only external hosts a free view may load library files from. */
export const PINNED_CDN_HOSTS = [
  "cdn.jsdelivr.net",
  "unpkg.com",
  "cdnjs.cloudflare.com",
  "esm.sh",
] as const;

/** Exact pinned library file URLs with SRI hashes (sha384). */
export const PINNED_LIBRARY_URLS: readonly PinnedLibraryAsset[] = [
  {
    host: "cdn.jsdelivr.net",
    url: "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js",
    integrity: "sha384-61S/Nu32S3E5+n+KpCOTb2eRYps6fVKm+9Gz1QBvSePFthb46f063Aa/qe/lykFZ",
  },
  {
    host: "cdn.jsdelivr.net",
    url: "https://cdn.jsdelivr.net/npm/3dmol@2.4.2/build/3Dmol-min.js",
    integrity: "sha384-zxWwO8usW1MzUHquSL3foT+Cw2ndelPQ5bNzHVYdKGiJ0vqvqQ8Y9XeKLmotffmQ",
  },
  {
    host: "unpkg.com",
    url: "https://unpkg.com/three@0.160.0/build/three.module.js",
    integrity: "sha384-61S/Nu32S3E5+n+KpCOTb2eRYps6fVKm+9Gz1QBvSePFthb46f063Aa/qe/lykFZ",
  },
  {
    host: "unpkg.com",
    url: "https://unpkg.com/3dmol@2.4.2/build/3Dmol-min.js",
    integrity: "sha384-zxWwO8usW1MzUHquSL3foT+Cw2ndelPQ5bNzHVYdKGiJ0vqvqQ8Y9XeKLmotffmQ",
  },
  {
    host: "cdnjs.cloudflare.com",
    url: "https://cdnjs.cloudflare.com/ajax/libs/three.js/0.160.0/three.module.min.js",
    integrity: "sha384-8/hf5tabFfIo0BPku31TKUvGIKpWGYaMwNtlSNqNyZzXgZCMd4lnOGWbJElML9dv",
  },
  {
    host: "cdnjs.cloudflare.com",
    url: "https://cdnjs.cloudflare.com/ajax/libs/3Dmol/2.4.2/3Dmol-min.js",
    integrity: "sha384-zxWwO8usW1MzUHquSL3foT+Cw2ndelPQ5bNzHVYdKGiJ0vqvqQ8Y9XeKLmotffmQ",
  },
  {
    host: "esm.sh",
    url: "https://esm.sh/three@0.160.0",
    integrity: "sha384-1Rw9DFUU63vuZa6BprzfkBksW5qo7p2FIxYMqJLvO3bQYfb5/Gb9kHp868zd3HHk",
  },
  {
    host: "esm.sh",
    url: "https://esm.sh/three@0.160.0/es2022/three.mjs",
    integrity: "sha384-7usqjIeM/fPRb7yfsJInnN99KElsdmCRiMmn/EG3AeQ7/H5n6gW1exrZ3hoTQSoS",
  },
];

const PINNED_BY_URL = new Map(PINNED_LIBRARY_URLS.map((asset) => [asset.url, asset]));

/** XML namespace URIs are identifiers, never network requests. */
export const FREE_VIEW_NAMESPACE_URLS = [
  "http://www.w3.org/2000/svg",
  "http://www.w3.org/1999/xlink",
  "http://www.w3.org/1999/xhtml",
  "http://www.w3.org/1998/Math/MathML",
  "http://www.w3.org/XML/1998/namespace",
  "http://www.w3.org/2000/xmlns/",
] as const;

const XML_NAMESPACE_URIS = new Set<string>(FREE_VIEW_NAMESPACE_URLS);

const EXTERNAL_URL_PATTERN = /(?:https?:)?\/\/[^\s"'`<>()\\]+/gi;
const META_REFRESH_PATTERN = /<meta\b[^>]*http-equiv\s*=\s*["']?refresh\b[^>]*>/gi;

export function isPinnedLibraryUrl(url: string): boolean {
  return PINNED_BY_URL.has(url);
}

export function pinnedLibraryAsset(url: string): PinnedLibraryAsset | null {
  return PINNED_BY_URL.get(url) ?? null;
}

function decodeBasicEntities(text: string): string {
  return text.replace(
    /&#x([0-9a-fA-F]+);?|&#(\d+);?|&(amp|lt|gt|quot|apos);?/g,
    (match, hex: string | undefined, dec: string | undefined, named: string | undefined) => {
      if (hex) return String.fromCodePoint(Number.parseInt(hex, 16));
      if (dec) return String.fromCodePoint(Number.parseInt(dec, 10));
      if (named === "amp") return "&";
      if (named === "lt") return "<";
      if (named === "gt") return ">";
      if (named === "quot") return '"';
      if (named === "apos") return "'";
      return match;
    },
  );
}

/** All external URL-like tokens in free view HTML or CSS/JS text. */
export function externalUrlsIn(text: string): string[] {
  const decoded = decodeBasicEntities(text);
  const matches = decoded.match(EXTERNAL_URL_PATTERN) ?? [];
  return matches.filter((candidate) => !XML_NAMESPACE_URIS.has(candidate));
}

export type FreeViewHtmlCheck = { ok: true } | { ok: false; url: string };

/** Every external URL in the free view HTML must exactly match a pinned file. */
export function validateFreeViewHtml(html: string): FreeViewHtmlCheck {
  for (const url of externalUrlsIn(html)) {
    if (!isPinnedLibraryUrl(url)) return { ok: false, url };
  }
  return { ok: true };
}

/** Strict CSP: no egress except exact pinned library files; no eval, forms, frames. */
export function buildFreeViewCsp(): string {
  const urls = PINNED_LIBRARY_URLS.map((asset) => asset.url).join(" ");
  return [
    "default-src 'none'",
    `script-src 'unsafe-inline' ${urls}`,
    `style-src 'unsafe-inline' ${urls}`,
    "img-src data: blob:",
    "media-src data: blob:",
    "font-src data:",
    "connect-src 'none'",
    "frame-src 'none'",
    "object-src 'none'",
    "form-action 'none'",
    "base-uri 'none'",
    `trusted-types ${FREE_VIEW_POLICY_NAME}`,
    "require-trusted-types-for 'script'",
  ].join("; ");
}

export const FREE_VIEW_CSP = buildFreeViewCsp();

export function clampFreeViewHeight(height: number | undefined): number | null {
  if (typeof height !== "number" || !Number.isFinite(height) || height <= 0) return null;
  return Math.min(FREE_VIEW_MAX_HEIGHT, Math.max(FREE_VIEW_MIN_HEIGHT, height));
}

/** Adds pinned SRI + CORS attributes to external script/link tags. */
export function applyPinnedIntegrity(html: string): string {
  return html.replace(/<(script|link)\b[^>]*>/gi, (tag) => {
    const attribute = /\b(?:src|href)\s*=\s*(?:"([^"]*)"|'([^']*)')/i.exec(tag);
    if (!attribute) return tag;
    const url = (attribute[1] ?? attribute[2] ?? "").trim();
    const asset = pinnedLibraryAsset(url);
    if (!asset) return tag;
    const stripped = tag
      .replace(/\s+integrity\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, "")
      .replace(/\s+crossorigin(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?/gi, "");
    return stripped.replace(
      /(\s*\/?>)$/,
      ` integrity="${asset.integrity}" crossorigin="anonymous"$1`,
    );
  });
}

/** JSON safe for an inline script: escapes "<" and line separators. */
export function serializeInjectedData(data: unknown): string {
  const json = JSON.stringify(data ?? null);
  const serialized = json === undefined ? "null" : json;
  return serialized
    .replace(/</g, "\\u003c")
    .replace(/\u2028/g, "\\u2028")
    .replace(/\u2029/g, "\\u2029");
}

export function buildFreeViewGuardScript(token: string): string {
  return `(function(){"use strict";var ALLOWED=${JSON.stringify(
    PINNED_LIBRARY_URLS.map((asset) => asset.url),
  )};var NAMESPACES=${JSON.stringify(
    Array.from(XML_NAMESPACE_URIS),
  )};var POLICY=${JSON.stringify(FREE_VIEW_POLICY_NAME)};var TOKEN=${JSON.stringify(
    token,
  )};var CONTINUE=${JSON.stringify(FREE_VIEW_CONTINUE_MESSAGE)};var MAX=${
    FREE_VIEW_CONTINUE_MAX_CHARS
  };var URL_RE=/(?:https?:)?\\/\\/[^\\s"'\\x60<>()\\\\]+/gi;var GESTURE_WINDOW=2000;
var lastGesture=0;
function isAllowed(value){if(typeof value!=="string")return false;var url=value.trim();for(var i=0;i<ALLOWED.length;i++){if(ALLOWED[i]===url)return true}return false}
function isNamespace(value){for(var i=0;i<NAMESPACES.length;i++){if(NAMESPACES[i]===value)return true}return false}
function checkHtml(value){var text=typeof value==="string"?value:String(value);URL_RE.lastIndex=0;var m;while((m=URL_RE.exec(text))){if(isNamespace(m[0]))continue;if(!isAllowed(m[0]))throw new TypeError("sextans-free-view: blocked external URL")}return text}
function block(message){throw new TypeError("sextans-free-view: "+message)}
var policy=null;
try{if(typeof trustedTypes!=="undefined"&&trustedTypes&&typeof trustedTypes.createPolicy==="function"){policy=trustedTypes.createPolicy(POLICY,{createHTML:checkHtml,createScriptURL:function(value){if(!isAllowed(value))block("blocked script URL");return value},createScript:function(){block("eval is blocked")}})}}catch(error){policy=null}
function trustedHtml(value){return policy?policy.createHTML(String(value)):checkHtml(value)}
function trustedScriptUrl(value){if(!isAllowed(value))block("blocked script URL");return policy?policy.createScriptURL(String(value)):String(value)}
window.${FREE_VIEW_TRUST_GLOBAL}={createHTML:trustedHtml,createScriptURL:trustedScriptUrl,isAllowedUrl:isAllowed};
["click","pointerdown","keydown","touchend"].forEach(function(name){addEventListener(name,function(event){if(event&&event.isTrusted)lastGesture=Date.now()},true)});
window.${FREE_VIEW_CONTINUE_HELPER}=function(text){if(typeof text!=="string")return false;var value=text.trim();if(!value||value.length>MAX)return false;if(!lastGesture||Date.now()-lastGesture>GESTURE_WINDOW)return false;if(typeof navigator!=="undefined"&&navigator.userActivation&&navigator.userActivation.isActive===false)return false;parent.postMessage({type:CONTINUE,text:value,token:TOKEN},"*");return true};
function validateUrlAttribute(tag,attr,value){if(value==null)return;var raw=String(value).trim();if(!raw)return;var name=String(attr).toLowerCase();if(name==="srcdoc"){checkHtml(raw);return}if(name!=="src"&&name!=="href"&&name!=="action"&&name!=="formaction"&&name!=="data"&&name!=="poster"&&name!=="xlink:href")return;var upper=String(tag||"").toUpperCase();if(name==="href"&&(upper==="A"||upper==="AREA")){if(/^javascript:/i.test(raw)||/^data:/i.test(raw))block("blocked link");if(raw.charAt(0)==="#")return;if(!isAllowed(raw))block("blocked link");return}if((upper==="IMG"||upper==="AUDIO"||upper==="VIDEO"||upper==="SOURCE"||upper==="TRACK")&&/^(data:|blob:)/i.test(raw))return;if(isAllowed(raw))return;block("blocked external URL")}
function inspectElement(element){if(!element||element.nodeType!==1)return;var tag=String(element.tagName||"").toUpperCase();if(tag==="IFRAME"||tag==="FRAME"||tag==="OBJECT"||tag==="EMBED"||tag==="BASE"||tag==="FORM")block("blocked element "+tag);if(tag==="META"&&String(element.getAttribute&&element.getAttribute("http-equiv")||"").toLowerCase()==="refresh")block("blocked meta refresh");for(var i=0;i<element.attributes.length;i++){var attribute=element.attributes[i];validateUrlAttribute(tag,attribute.name,attribute.value)}if((tag==="SCRIPT"||tag==="STYLE")&&element.textContent)checkHtml(element.textContent);for(var j=0;j<element.children.length;j++)inspectElement(element.children[j])}
var setAttribute=Element.prototype.setAttribute;Element.prototype.setAttribute=function(name,value){var lower=String(name).toLowerCase();validateUrlAttribute(this.tagName,lower,value);if(lower==="http-equiv"&&String(value).toLowerCase()==="refresh"&&String(this.tagName).toUpperCase()==="META")block("blocked meta refresh");return setAttribute.call(this,name,value)};
function guardInsert(node){if(node&&node.nodeType===1)inspectElement(node);return node}
var appendChild=Node.prototype.appendChild;Node.prototype.appendChild=function(node){guardInsert(node);return appendChild.call(this,node)};
var insertBefore=Node.prototype.insertBefore;Node.prototype.insertBefore=function(node,reference){guardInsert(node);return insertBefore.call(this,node,reference)};
var replaceChild=Node.prototype.replaceChild;Node.prototype.replaceChild=function(node,old){guardInsert(node);return replaceChild.call(this,node,old)};
function wrapHtmlSetter(proto,prop){if(!proto)return;var descriptor=Object.getOwnPropertyDescriptor(proto,prop);if(!descriptor||!descriptor.set)return;Object.defineProperty(proto,prop,{configurable:true,enumerable:descriptor.enumerable,get:descriptor.get,set:function(value){var text=String(value);checkHtml(text);value=policy?policy.createHTML(text):text;return descriptor.set.call(this,value)}})}
wrapHtmlSetter(Element.prototype,"innerHTML");wrapHtmlSetter(Element.prototype,"outerHTML");
if(typeof Element!=="undefined"&&Element.prototype.insertAdjacentHTML){var insertAdjacentHTML=Element.prototype.insertAdjacentHTML;Element.prototype.insertAdjacentHTML=function(position,value){var text=checkHtml(String(value));return insertAdjacentHTML.call(this,position,policy?policy.createHTML(text):text)}}
if(typeof document!=="undefined"){document.write=function(){for(var i=0;i<arguments.length;i++)checkHtml(String(arguments[i]))};document.writeln=document.write}
function wrapTextSetter(prop){var descriptor=Object.getOwnPropertyDescriptor(Node.prototype,prop);if(!descriptor||!descriptor.set)return;Object.defineProperty(Node.prototype,prop,{configurable:true,enumerable:descriptor.enumerable,get:descriptor.get,set:function(value){if(String(this.tagName||"").toUpperCase()==="SCRIPT"||String(this.tagName||"").toUpperCase()==="STYLE")checkHtml(String(value));return descriptor.set.call(this,value)}})}
wrapTextSetter("textContent");wrapTextSetter("nodeValue");
function guardProperty(proto,prop,tag){if(!proto)return;var descriptor=Object.getOwnPropertyDescriptor(proto,prop);if(!descriptor||!descriptor.set)return;Object.defineProperty(proto,prop,{configurable:true,enumerable:descriptor.enumerable,get:descriptor.get,set:function(value){var text=String(value);validateUrlAttribute(tag,prop,text);if(tag==="SCRIPT"&&policy){try{value=policy.createScriptURL(text)}catch(error){block("blocked script URL")}}return descriptor.set.call(this,value)}})}
guardProperty(HTMLScriptElement.prototype,"src","SCRIPT");guardProperty(HTMLLinkElement.prototype,"href","LINK");guardProperty(HTMLImageElement.prototype,"src","IMG");guardProperty(HTMLIFrameElement.prototype,"src","IFRAME");guardProperty(HTMLFormElement.prototype,"action","FORM");guardProperty(HTMLObjectElement.prototype,"data","OBJECT");guardProperty(HTMLEmbedElement.prototype,"src","EMBED");guardProperty(HTMLBaseElement.prototype,"href","BASE");
if(typeof window.fetch==="function"){window.fetch=function(){return Promise.reject(new TypeError("sextans-free-view: network is disabled"))}}
if(typeof XMLHttpRequest!=="undefined"){XMLHttpRequest.prototype.open=function(){block("network is disabled")};XMLHttpRequest.prototype.send=function(){block("network is disabled")}}
if(typeof navigator!=="undefined"){if(navigator.sendBeacon)navigator.sendBeacon=function(){return false}}
if(typeof WebSocket!=="undefined"){window.WebSocket=function(){block("network is disabled")}}
if(typeof EventSource!=="undefined"){window.EventSource=function(){block("network is disabled")}}
window.open=function(){return null};
var selfScript=document.currentScript||document.getElementById(${JSON.stringify(FREE_VIEW_GUARD_SCRIPT_ID)});if(selfScript&&selfScript.parentNode){selfScript.parentNode.removeChild(selfScript)}
})();`;
}

export function buildFreeViewReporterScript(): string {
  return `(function(){var last=0,vh=0,over=null,walked=false,grew=false,seen=innerHeight;function size(){return Math.ceil(document.documentElement.getBoundingClientRect().height)}function fit(){[document.documentElement,document.body].forEach(function(x){if(x){x.style.setProperty("min-height","0","important");x.style.setProperty("height","auto","important")}});if(walked)return;walked=true;var v=innerHeight;[].forEach.call(document.querySelectorAll("body *"),function(x){var c=getComputedStyle(x);if(Math.abs(parseFloat(c.minHeight)-v)<=1||Math.abs(parseFloat(c.height)-v)<=1)x.style.setProperty("box-sizing","border-box","important")})}function send(){if(!innerHeight)return addEventListener("resize",send,{once:true});var h=size(),v=innerHeight,o=h-v,tied=(grew||v!==seen)&&o>1&&over!==null&&v!==vh&&Math.abs(o-over)<=1;grew=false;seen=v;vh=v;over=o;if(tied){fit();h=size();if(h>=last)return}if(Math.abs(h-last)>1){last=h;parent.postMessage({type:${JSON.stringify(
    FREE_VIEW_HEIGHT_MESSAGE,
  )},height:h},"*")}}addEventListener("message",function(e){if(e.source!==parent)return;if(e.data===${JSON.stringify(
    FREE_VIEW_MEASURE_MESSAGE,
  )}){last=0;send()}else if(e.data&&e.data.type===${JSON.stringify(
    FREE_VIEW_SCHEME_MESSAGE,
  )}){var style=document.querySelector("style");if(style&&style.sheet&&style.sheet.cssRules&&style.sheet.cssRules[0])style.sheet.cssRules[0].style.colorScheme=e.data.scheme}});function mark(){grew=size()>last+1;seen=innerHeight}addEventListener("resize",mark);addEventListener("load",function(){send();setTimeout(function(){removeEventListener("resize",mark);addEventListener("resize",mark)})});new ResizeObserver(send).observe(document.documentElement);send()})();`;
}

export function buildFreeViewStayScript(): string {
  return `(function(){addEventListener("click",function(e){var a=e.target&&e.target.closest&&e.target.closest("a[href],area[href]"),h=a?a.getAttribute("href").trim():"";if(!a||/^javascript:/i.test(h))return;e.preventDefault();if(h[0]==="#"){var t=document.getElementById(h.slice(1));if(location.hash===h&&t)t.scrollIntoView();else location.hash=h.slice(1)}},true)})();`;
}

function escapeAttribute(value: string): string {
  return value.replace(/&/g, "&amp;").replace(/"/g, "&quot;");
}

export interface FreeViewDocumentOptions {
  html: string;
  data: unknown;
  scheme: "light" | "dark";
  token: string;
}

/** Builds the sandboxed srcdoc with strict CSP, injected data and guard scripts first. */
export function buildFreeViewSrcDoc({
  html,
  data,
  scheme,
  token,
}: FreeViewDocumentOptions): string {
  const sanitizedHtml = applyPinnedIntegrity(html).replace(META_REFRESH_PATTERN, "");
  return [
    "<!doctype html>",
    '<meta charset="utf-8">',
    `<meta http-equiv="Content-Security-Policy" content="${escapeAttribute(FREE_VIEW_CSP)}">`,
    '<meta name="viewport" content="width=device-width,initial-scale=1">',
    `<style>:root{color-scheme:${scheme}}html,body{margin:0}body{font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}</style>`,
    `<script>window.${FREE_VIEW_DATA_GLOBAL}=${serializeInjectedData(data)};</script>`,
    `<script id="${FREE_VIEW_GUARD_SCRIPT_ID}">${buildFreeViewGuardScript(token)}</script>`,
    `<script>${buildFreeViewReporterScript()}</script>`,
    `<script>${buildFreeViewStayScript()}</script>`,
    sanitizedHtml,
  ].join("");
}
