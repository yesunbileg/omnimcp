// Only the OS sandbox supplied by chatgpt_auth.py is a security boundary.
// No credentials, host filesystem, network or browser are available to this process.
'use strict';
const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
let source = input.source;
const start = source.indexOf('function o(){');
const end = source.indexOf('function p(){', start);
if (start < 0 || end < 0) throw new Error('Unsupported module');
source = source.slice(0, start) +
  'function o(){return globalThis.__requestKey;}' + source.slice(end);
const context = vm.createContext({
  __input: JSON.stringify({key: input.key, challenge: input.challenge,
    profile: input.profile, snapshot: input.snapshot}),
  setTimeout, clearTimeout,
  atob: s => Buffer.from(String(s), 'base64').toString('latin1'),
  btoa: s => Buffer.from(String(s), 'latin1').toString('base64'),
});
vm.runInContext(`
  const data = JSON.parse(__input);
  globalThis.__requestKey = data.key;
  globalThis.__requirements = {turnstile:data.challenge,proofofwork:{required:false}};
  globalThis.window = globalThis;
  const snapshot = data.snapshot;
  globalThis.screen = snapshot.screen;
  globalThis.navigator = {...snapshot.navigator,
    storage:{estimate:()=>Promise.resolve(snapshot.storage)}};
  globalThis.location = snapshot.location;
  globalThis.history = snapshot.history;
  if(snapshot.routerPresent)globalThis.__reactRouterContext={
    state:{loaderData:{root:{clientBootstrap:snapshot.routerBootstrap}}}};
  function styleValues(text) {
    return Object.fromEntries(String(text).split(';')
      .map(p=>p.split(':').map(s=>s.trim())).filter(p=>p.length===2));
  }
  function cssName(key){return key.replace(/[A-Z]/g,c=>'-'+c.toLowerCase());}
  function element(tag) {
    const values={};
    const style=new Proxy(values,{
      get:(t,k)=>k==='cssText'?Object.entries(t)
        .map(([a,b])=>cssName(a)+': '+b+';').join(' '):(t[k]||''),
      set:(t,k,v)=>{if(k==='cssText')Object.assign(t,styleValues(v));
        else t[k]=String(v);return true;}
    });
    const e={tagName:String(tag).toUpperCase(),style,innerText:'',width:300,height:150};
    e.getBoundingClientRect=()=>{
      const actual=Object.fromEntries(Object.entries(values).map(([k,v])=>[cssName(k),v]));
      const match=snapshot.recorded.measurements.find(m=>
        m.text===e.innerText&&JSON.stringify(styleValues(m.style))===JSON.stringify(actual));
      if(!match)throw new Error('Unsupported captured measurement');
      return {...match.rect,toJSON:()=>({...match.rect})};
    };
    e.getContext=kind=>{
      const captured=snapshot.recorded.webgl[kind];
      if(!captured)return null;
      return {
        getExtension:name=>name==='WEBGL_debug_renderer_info'?captured.extension:null,
        getParameter:key=>{
          if(!(key in captured.parameters))throw new Error('Unsupported WebGL property');
          return captured.parameters[key];
        }
      };
    };
    return e;
  }
  globalThis.document={location:snapshot.location,
    scripts:snapshot.document.scripts.map(src=>({src})),
    documentElement:{getAttribute:()=>snapshot.document.build},
    createElement:element,body:{appendChild:e=>e,removeChild:e=>e}};
  globalThis.performance={now:()=>Date.now()-data.profile[17],timeOrigin:data.profile[17]};
  function storage() {
    const values=new Map;
    return {getItem:k=>values.get(k)??null,setItem:(k,v)=>values.set(String(k),String(v))};
  }
  globalThis.localStorage=storage();globalThis.sessionStorage=storage();
`,context,{timeout:500});
const factory=vm.runInContext(source,context,{timeout:500});
const output={};
function requireModule(){return {a:()=>input.profile[14]};}
requireModule.d=(target,definitions)=>{
  for(const [name,getter] of Object.entries(definitions))
    Object.defineProperty(target,name,{get:getter});
};
factory(null,output,requireModule);
Promise.race([
  output.f(async()=>vm.runInContext('__requirements',context)),
  new Promise((_,reject)=>setTimeout(()=>reject(new Error('Runtime timeout')),1500))
]).then(result=>{
  process.stdout.write(JSON.stringify({token:result.turnstileToken}));
  process.exit(0);
}).catch(()=>{
  process.stdout.write(JSON.stringify({error:'unsupported_vm_challenge'}));
  process.exit(1);
});
