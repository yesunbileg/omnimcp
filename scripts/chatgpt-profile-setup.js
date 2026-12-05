// Explicit initial setup only. Record real device values; never run in normal jobs.
const fs = require('node:fs');
const path = require('node:path');
const config = state.chatgptBootstrap;
if (!config || !/^g-p-[a-zA-Z0-9]+$/.test(config.project_id || '') ||
    !/^[0-9a-f-]{36}$/i.test(config.setup_conversation_id || '')) {
  throw new Error('Set chatgptBootstrap to the intended Project and an ordinary setup chat.');
}
const setupUrl = 'https://chatgpt.com/g/'+config.project_id+'/c/'+config.setup_conversation_id;
state.profilePage = await context.newPage();
await state.profilePage.addInitScript(() => {
  const recorded = {webgl: {}, measurements: []};
  Object.defineProperty(window, '__yeskoInitialCapture', {value: recorded});
  const originalRect = Element.prototype.getBoundingClientRect;
  Element.prototype.getBoundingClientRect = function() {
    const value = originalRect.call(this);
    if (this.tagName === 'DIV' && this.style && this.innerText?.length < 256) {
      const stack = new Error().stack || '';
      const fromVM = Array.from(stack.matchAll(/646436\.68ab2e901b\.js:1:(\d+)/g))
        .some(m => Number(m[1]) >= 650081 && Number(m[1]) <= 656720);
      if (fromVM || this.style.fontFamily.includes('Arial')) {
        recorded.measurements.push({text:this.innerText,style:this.style.cssText,rect:value.toJSON()});
      }
    }
    return value;
  };
  const create = document.createElement.bind(document);
  document.createElement = function(tag, ...args) {
    const element = create(tag, ...args);
    if (String(tag).toLowerCase() === 'canvas') {
      const get = element.getContext.bind(element);
      element.getContext = function(kind, ...parameters) {
        const gl = get(kind, ...parameters);
        if (gl && ['webgl','webgl2','experimental-webgl'].includes(kind)) {
          const ext = gl.getExtension('WEBGL_debug_renderer_info');
          if (ext) recorded.webgl[kind] = {
            extension: {UNMASKED_VENDOR_WEBGL: ext.UNMASKED_VENDOR_WEBGL,
                        UNMASKED_RENDERER_WEBGL: ext.UNMASKED_RENDERER_WEBGL},
            parameters: {
              [ext.UNMASKED_VENDOR_WEBGL]: gl.getParameter(ext.UNMASKED_VENDOR_WEBGL),
              [ext.UNMASKED_RENDERER_WEBGL]: gl.getParameter(ext.UNMASKED_RENDERER_WEBGL),
            },
          };
        }
        return gl;
      };
    }
    if (String(tag).toLowerCase() === 'div') {
      const rect = element.getBoundingClientRect.bind(element);
      element.getBoundingClientRect = function() {
        const value = rect();
        if (element.style.position === 'fixed' && element.style.fontFamily.includes('Arial')) {
          recorded.measurements.push({text: element.innerText, style: element.style.cssText,
            rect: value.toJSON()});
        }
        return value;
      };
    }
    return element;
  };
});
const events = [];
let ready;
const finalized = new Promise(resolve=>{ready=resolve;});
state.profilePage.on('response', async response=>{
  if (!response.url().includes('/backend-api/sentinel/')) return;
  try {
    const record = {path:new URL(response.url()).pathname, status:response.status(),
      body:await response.json(), request:response.request()};
    events.push(record);
    if (record.path.endsWith('/finalize') && record.status === 200) ready(record);
  } catch {}
});
try {
  await state.profilePage.goto(setupUrl,
    {waitUntil:'commit',timeout:20000});
  console.log('Setup URL:',state.profilePage.url());
  console.log(await snapshot({page:state.profilePage,search:/Agents|Log in|Verify/i}));
  const logs=await getLatestLogs({page:state.profilePage,sinceLastCall:true});
  console.log({page_logs_observed:logs.length});
  const final = await Promise.race([finalized,
    new Promise((_,reject)=>setTimeout(()=>reject(new Error('Initial profile setup timed out.')),120000))]);
  const prepared = events.find(e=>e.path.endsWith('/prepare')&&e.status===200);
  if (!prepared || !new URL(state.profilePage.url()).pathname.split('/')[2]?.startsWith(config.project_id)) {
    throw new Error('Correct Agents Project and verification required.');
  }
  await state.profilePage.getByRole('link',{name:config.project_name||'Agents',exact:true}).waitFor({state:'visible',timeout:30000});
  const snapshot = await state.profilePage.evaluate(async()=>{
    const nav = {};
    for (const key of ['userAgent','language','languages','hardwareConcurrency','platform',
      'vendor','maxTouchPoints','deviceMemory','webdriver','cookieEnabled','onLine',
      'doNotTrack','pdfViewerEnabled','appVersion','appName','appCodeName','product','productSub',
      'vendorSub']) nav[key] = navigator[key];
    nav.plugins=Array.from(navigator.plugins).map(p=>({name:p.name,description:p.description,filename:p.filename,length:p.length}));
    nav.mimeTypes=Array.from(navigator.mimeTypes).map(p=>({type:p.type,description:p.description,suffixes:p.suffixes}));
    const screenValues = {};
    for (const key of ['width','height','availWidth','availHeight','availLeft','availTop',
      'colorDepth','pixelDepth']) screenValues[key] = screen[key];
    const router=window.__reactRouterContext;
    const root = router?.state?.loaderData?.root ?? router?.loaderData?.root;
    const bootstrap = root?.clientBootstrap;
    const contextValues = {};
    for (const key of ['cfConnectingIp','cfIpCity','cfIpLatitude','cfIpLongitude','userRegion']) {
      if (bootstrap && key in bootstrap) contextValues[key] = bootstrap[key];
    }
    return {navigator:nav,screen:screenValues,storage:await navigator.storage.estimate(),
      document:{scripts:Array.from(document.scripts).map(e=>e.src),
        build:document.documentElement.getAttribute('data-build')},
      location:{href:location.href,search:location.search},history:{length:history.length},
      routerPresent:!!window.__reactRouterContext,routerBootstrap:contextValues,
      routerShape:{keys:Object.keys(router||{}),stateKeys:Object.keys(router?.state||{}),
        directRootKeys:Object.keys(router?.loaderData?.root||{}),stateRootKeys:Object.keys(router?.state?.loaderData?.root||{}),
        bootstrapKeys:Object.keys(bootstrap||{})},
      recorded:window.__yeskoInitialCapture};
  });
  const privateDir = path.join(require('node:os').homedir(),'.local/state/omnimcp/chatgpt/');
  const info = fs.lstatSync(privateDir);
  if (info.isSymbolicLink() || !info.isDirectory() || info.uid !== process.getuid() ||
      (info.mode & 0o077)) throw new Error('Setup directory must be private and owned by this user.');
  const save=(name,value)=>{fs.writeFileSync(privateDir+name,JSON.stringify(value),{mode:0o600});fs.chmodSync(privateDir+name,0o600);};
  save('device-profile.json',snapshot);
  save('vm-discovery.json',{requirements:prepared.body, request_key:prepared.request.postDataJSON().p,
    browser_vm_result:final.request.postDataJSON().turnstile,
    profile_proof:final.request.postDataJSON().proofofwork,
    headers:await final.request.allHeaders()});
  console.log({real_profile_saved:true,webgl_contexts:Object.keys(snapshot.recorded.webgl),
    font_measurements:snapshot.recorded.measurements.length,router_present:snapshot.routerPresent});
} finally {
  if (!state.profilePage.isClosed()) await state.profilePage.close();
}
