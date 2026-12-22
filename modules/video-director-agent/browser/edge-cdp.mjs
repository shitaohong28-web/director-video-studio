// Transport reused from the existing cdp-client.mjs. Page operations are now a
// fixed allowlist, gated by the user's real "接管" and a persistent target lock.
import fs from 'node:fs';
import path from 'node:path';
import {pathToFileURL,fileURLToPath} from 'node:url';
import {execFileSync} from 'node:child_process';

export const OPERATIONS = new Set(['observe','seek','play','pause','background','theater','captions-off','quality','player-layout','window','screenshot','transcript','monitor']);
export const SKIP_BUTTON_SELECTOR='button.ytp-skip-ad-button,button.ytp-ad-skip-button-modern,button.ytp-ad-skip-button,.ytp-ad-skip-button-container button';
export const AD_UI_SELECTOR='.ytp-ad-text,.ytp-ad-duration-remaining,.ytp-ad-preview-text,'+SKIP_BUTTON_SELECTOR;
export function readAdUi(doc=document,selector=AD_UI_SELECTOR) {
 const player=doc.querySelector('#movie_player');
 const visible=[...(player?.querySelectorAll(selector)||[])].some(e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>0&&r.height>0&&r.bottom>0&&r.right>0&&r.top<innerHeight&&r.left<innerWidth&&s.display!=='none'&&s.visibility!=='hidden'&&Number(s.opacity)>0;});
 return {player_class:!!player&&(player.classList.contains('ad-showing')||player.classList.contains('ad-interrupting')),visible_ad_ui:visible};
}
export function playerReady(video) {
 return !!video&&!video.error&&video.readyState>=2&&video.width>0&&video.height>0;
}
export function validateCaptureObservation(observation) {
 const v=observation.video;
 if(!playerReady(v)||v.paused||v.ended||v.readyState<3||observation.readiness_transition)throw new Error('PLAYBACK_INTERRUPTED_CAPTURE_INVALID');
}
export function matchesSource(actual, expected, id) {
  let a, e;
  try { a=new URL(actual); e=new URL(expected); } catch { return false; }
  if(a.protocol!=='https:' || a.username || a.password) return false;
  if(id) {
    if(!['youtube.com','www.youtube.com','m.youtube.com'].includes(a.hostname)) return false;
    const actualId=a.pathname==='/watch' && a.searchParams.getAll('v').length===1 ? a.searchParams.get('v') : /^\/(shorts|live|embed)\/([\w-]{11})$/.exec(a.pathname)?.[2];
    return actualId===id;
  }
  a.hash=''; e.hash=''; return a.href===e.href;
}
export function validateOperation(action) {
  if(!OPERATIONS.has(action.op)) throw new Error('OPERATION_FORBIDDEN: navigation, reload, search and arbitrary CDP/JavaScript are not exposed');
  if('openPanel' in action&&(action.op!=='transcript'||typeof action.openPanel!=='boolean'))throw new Error('TRANSCRIPT_PANEL_FLAG_REQUIRED');
  if(action.op==='quality' && action.height!==1080) throw new Error('QUALITY_ONLY_NORMAL_UI_1080P');
  if(action.op==='seek' && (!Number.isFinite(action.seconds)||action.seconds<0)) throw new Error('INVALID_SEEK');
  if(action.op==='monitor' && (!Number.isFinite(action.seconds)||action.seconds<=0||action.seconds>40)) throw new Error('MONITOR_MAX_40_SECONDS');
}
export function openTranscriptPanel() {
  const panel=document.querySelector('ytd-engagement-panel-section-list-renderer[target-id="engagement-panel-searchable-transcript"]');
  if(panel?.getAttribute('visibility')==='ENGAGEMENT_PANEL_VISIBILITY_EXPANDED')return {state:'ALREADY_OPEN',clicked:false};
  const selected=[...document.querySelectorAll('ytd-engagement-panel-section-list-renderer[visibility="ENGAGEMENT_PANEL_VISIBILITY_EXPANDED"] [role="tab"][aria-selected="true"]')].some(e=>/^(转写文稿|Transcript)$/i.test((e.innerText||'').trim()));
  if(selected)return {state:'ALREADY_OPEN',clicked:false};
  const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden';};
  const label=e=>(e.innerText||e.getAttribute('aria-label')||'').replace(/\s+/g,' ').trim();
  const tabs=[...document.querySelectorAll('button')].filter(e=>visible(e)&&label(e)==='转写文稿');
  const show=[...document.querySelectorAll('button,tp-yt-paper-button')].filter(e=>visible(e)&&/^(显示转录文字|显示转写文稿|显示转录文稿|内容转文字|Show transcript)$/i.test(label(e)));
  const expand=[...document.querySelectorAll('tp-yt-paper-button#expand')].filter(e=>visible(e)&&/^(更多|展开|more)$/i.test(label(e)));
  const candidates=tabs.length?tabs:show.length?show:expand;
  if(candidates.length!==1)throw new Error('NORMAL_TRANSCRIPT_BUTTON_NOT_UNIQUE_OR_NOT_VISIBLE');
  const button=candidates[0],text=label(button);
  button.scrollIntoView({block:'center',behavior:'instant'});button.click();window.scrollTo({top:0,left:0,behavior:'instant'});
  return {state:tabs.length?'TRANSCRIPT_TAB_SELECTED':show.length?'TRANSCRIPT_OPEN_REQUESTED':'DESCRIPTION_EXPANDED',clicked:true,label:text,mechanism:'NORMAL_PAGE_BUTTON'};
}
export function readTranscriptSegments(doc=document) {
  const nodes=doc.querySelectorAll('ytd-transcript-segment-renderer,transcript-segment-view-model,yt-transcript-segment-view-model');
  const rows=[],seen=new Set();
  for(const node of nodes) {
    const timestamp=node.querySelector('.segment-timestamp')||node.querySelector('.ytwTranscriptSegmentViewModelTimestamp');
    const content=node.querySelector('.segment-text')||node.querySelector('.ytAttributedStringHost[role="text"]')||node.querySelector('yt-attributed-string');
    const time=(timestamp?.innerText||timestamp?.textContent||'').trim();
    const text=(content?.innerText||content?.textContent||'').replace(/\s+/g,' ').trim();
    if(!/^(?:\d+:)?[0-5]?\d:[0-5]\d$/.test(time)||!text)continue;
    const key=time+'\u0000'+text;
    if(!seen.has(key)){seen.add(key);rows.push({time,text});}
  }
  return rows;
}
export function transcriptPanelDiagnostics() {
  const panel=document.querySelector('ytd-engagement-panel-section-list-renderer[target-id="engagement-panel-searchable-transcript"]');
  const active=[...document.querySelectorAll('ytd-engagement-panel-section-list-renderer[visibility="ENGAGEMENT_PANEL_VISIBILITY_EXPANDED"]')].find(e=>[...e.querySelectorAll('[role="tab"][aria-selected="true"]')].some(t=>/^(转写文稿|Transcript)$/i.test((t.innerText||'').trim())));
  const root=active||panel||document;
  const selectors=['ytd-transcript-renderer','ytd-transcript-segment-renderer','transcript-segment-view-model','yt-transcript-segment-view-model','.ytwTranscriptSegmentViewModelHost'];
  const panels=[...document.querySelectorAll('ytd-engagement-panel-section-list-renderer')].map(e=>({target_id:e.getAttribute('target-id'),visibility:e.getAttribute('visibility'),text:e.getAttribute('visibility')==='ENGAGEMENT_PANEL_VISIBILITY_EXPANDED'?(e.innerText||'').replace(/\s+/g,' ').trim().slice(0,400):null}));
  const expanded=[...document.querySelectorAll('ytd-engagement-panel-section-list-renderer[visibility="ENGAGEMENT_PANEL_VISIBILITY_EXPANDED"]')].map(e=>({row_count:e.querySelectorAll('macro-markers-panel-item-view-model').length,tabs:[...e.querySelectorAll('[role="tab"]')].map(x=>({text:x.innerText,selected:x.getAttribute('aria-selected')}))}));
  const description=document.querySelector('ytd-watch-metadata #description')||document.querySelector('#description-inline-expander');
  const description_buttons=description?[...description.querySelectorAll('button,[role="button"],tp-yt-paper-button')].map(e=>({text:(e.innerText||e.getAttribute('aria-label')||'').replace(/\s+/g,' ').trim().slice(0,120),tag:e.tagName,id:e.id})).filter(e=>e.text).slice(0,25):[];
  const buttons=[...document.querySelectorAll('button,tp-yt-paper-button')].map(e=>{
    const text=(e.innerText||e.getAttribute('aria-label')||'').replace(/\s+/g,' ').trim();const rect=e.getBoundingClientRect();
    return {text,id:e.id,tag:e.tagName,visible:rect.width>0&&rect.height>0&&getComputedStyle(e).visibility!=='hidden'};
  }).filter(e=>e.visible&&/transcript|转录|转写|内容转文字|展开|更多|\bmore\b/i.test(e.text)).slice(0,12);
  return {panel_present:!!panel,format:active?'modern':panel?.getAttribute('visibility')==='ENGAGEMENT_PANEL_VISIBILITY_EXPANDED'?'legacy':'not_loaded',panel_visibility:(active||panel)?.getAttribute('visibility')||null,selector_counts:Object.fromEntries(selectors.map(s=>[s,root.querySelectorAll(s).length])),panel_status_text:(root===document?'':root.innerText||'').replace(/\s+/g,' ').trim().slice(0,400),visible_button_candidates:buttons,description_buttons,panels,expanded};
}
export function readPlayerDiagnostics(selected,doc=document) {
 const root=doc.querySelector('#movie_player');
 const geometry=e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return {x:r.x,y:r.y,width:r.width,height:r.height,display:s.display,visibility:s.visibility,opacity:s.opacity,in_view:r.width>0&&r.height>0&&r.bottom>0&&r.right>0&&r.top<innerHeight&&r.left<innerWidth&&s.display!=='none'&&s.visibility!=='hidden'&&Number(s.opacity)>0};};
 const controls=[...(root?.querySelectorAll('button,[role="button"]')||[])].map(e=>({label:(e.innerText||e.getAttribute('aria-label')||'').replace(/\s+/g,' ').trim().slice(0,120),class_name:String(e.className||'').slice(0,200),disabled:!!e.disabled,geometry:geometry(e)})).filter(e=>e.geometry.in_view&&/跳过|跳過|skip|广告|廣告|advert/i.test(e.label)).slice(0,12);
 const signs=[...(root?.querySelectorAll('.ytp-ad-text,.ytp-ad-duration-remaining,.ytp-ad-preview-text,.ytp-ad-player-overlay,.ytp-ad-simple-ad-badge,.ytp-ad-skip-button-modern,.ytp-skip-ad-button,.ytp-ad-skip-button-container')||[])].map(e=>({tag:e.tagName,class_name:String(e.className||'').slice(0,200),text:(e.innerText||'').replace(/\s+/g,' ').trim().slice(0,160),geometry:geometry(e)})).filter(e=>e.geometry.in_view).slice(0,12);
 const error=root?.querySelector('.ytp-error-content-wrap,.ytp-error-content');
 return {root_present:!!root,root_class:String(root?.className||'').slice(0,500),visible_ad_controls:controls,visible_ad_signs:signs,player_error_text:error&&geometry(error).in_view?(error.innerText||'').trim().slice(0,600):null,
  videos:[...doc.querySelectorAll('video')].slice(0,12).map((v,index)=>({index,selected:v===selected,in_movie_player:!!v.closest('#movie_player'),class_name:String(v.className||'').slice(0,160),parent_tag:v.parentElement?.tagName,parent_class:String(v.parentElement?.className||'').slice(0,160),ready_state:v.readyState,intrinsic_width:v.videoWidth,intrinsic_height:v.videoHeight,current_time:v.currentTime,duration:Number.isFinite(v.duration)?v.duration:null,paused:v.paused,protected:!!v.mediaKeys,geometry:geometry(v)})),
  iframe_hints:[...(root?.querySelectorAll('iframe')||[])].slice(0,8).map(e=>({title:(e.title||'').slice(0,100),class_name:String(e.className||'').slice(0,160),geometry:geometry(e)})),
  scope:'Visible UI and playback metadata only; no media URLs, streams, cookies, credentials, screenshots or cross-origin frame access.'};
}
const SELECT_VIDEO = `() => {
 const candidates=[...document.querySelectorAll('#movie_player video')];
 const scored=candidates.map(v=>{const r=v.getBoundingClientRect(),style=getComputedStyle(v);
  const width=Math.max(0,Math.min(r.right,innerWidth)-Math.max(r.left,0));
  const height=Math.max(0,Math.min(r.bottom,innerHeight)-Math.max(r.top,0));
  return {v,area:style.display!=='none'&&style.visibility!=='hidden'&&Number(style.opacity)>0?width*height:0};});
 scored.sort((a,b)=>b.area-a.area);return scored[0]?.area>0?scored[0].v:null;
}`;
const PLAYER = `(() => {
 const v=(${SELECT_VIDEO})();
 const p=document.querySelector('#movie_player'); const d=p?.getVideoData?.();
 const adUi=(${readAdUi.toString()})(document,${JSON.stringify(AD_UI_SELECTOR)});
 const visibleAdUi=adUi.visible_ad_ui,adClasses=adUi.player_class;
 const text=document.body?.innerText?.slice(0,5000)||'';
 const blocked=/异常流量|unusual traffic|confirm you.?re not a bot|确认您不是机器人|验证您是真人|人机验证/i.test(text);
 return {url:location.href,title:document.title,userAgent:navigator.userAgent,visibility:document.visibilityState,
 viewport:{width:innerWidth,height:innerHeight,dpr:devicePixelRatio,outerHeight:outerHeight},
 player_candidates:document.querySelectorAll('#movie_player video').length,video_id:d?.video_id||null,platform_block:blocked,ad_active:adClasses||visibleAdUi,ad_evidence:{player_class:adClasses,visible_ad_ui:visibleAdUi},
 observed_at:new Date().toISOString(),performance_ms:performance.now(),
 diagnostics:(!v||v.readyState<2||adClasses||visibleAdUi)?(${readPlayerDiagnostics.toString()})(v):null,
 video:v?{currentTime:v.currentTime,duration:Number.isFinite(v.duration)?v.duration:null,paused:v.paused,ended:v.ended,
 readyState:v.readyState,width:v.videoWidth,height:v.videoHeight,muted:v.muted,volume:v.volume,
 seeking:v.seeking,playbackRate:v.playbackRate,error:v.error?.code||null,protected:!!v.mediaKeys,
 quality:v.getVideoPlaybackQuality?.(),rect:v.getBoundingClientRect().toJSON()}:null};
})()`;
const read=p=>JSON.parse(fs.readFileSync(p,'utf8').replace(/^\uFEFF/,''));
function write(p,value) { fs.mkdirSync(path.dirname(p),{recursive:true}); const tmp=p+'.tmp'; fs.writeFileSync(tmp,JSON.stringify(value,null,2)+'\n');fs.renameSync(tmp,p); }

export async function run(args=process.argv.slice(2)) {
  const command=args.shift();const opts={};for(let i=0;i<args.length;i+=2)opts[args[i].replace(/^--/,'')]=args[i+1];
  if(!opts.job)throw new Error('JOB_REQUIRED');
  const job=path.resolve(opts.job), handoffPath=path.join(job,'browser_handoff.json');
  const manifest=read(path.join(job,'job_manifest.json'));
  const researchPath=path.join(job,'research/run.json');
  const expectedDuration=fs.existsSync(researchPath)?Number(read(researchPath).meta?.duration_seconds):NaN;
  if(manifest.state==='FINALIZED')throw new Error('FINALIZED_JOB_READ_ONLY');
  const h=read(handoffPath);
  if(command==='status') {console.log(JSON.stringify(h));return;}
  const privateHome=process.env.VIDEO_DIRECTOR_HOME || path.join(process.env.USERPROFILE,'.video-director');
  const edgeStateDir=process.env.VIDEO_DIRECTOR_EDGE_STATE || path.join(privateHome,'browser-edge');
  if(path.resolve(h.runtime_path)!==path.resolve(edgeStateDir,'runtime.json'))throw new Error('DEDICATED_RUNTIME_PATH_REQUIRED');
  const r=read(h.runtime_path);
  if(path.resolve(r.profile)!==path.resolve(edgeStateDir,'profile'))throw new Error('DEDICATED_EDGE_PROFILE_REQUIRED');
  if(r.browser!=='Microsoft Edge'||h.browser!=='Microsoft Edge'||h.session_id_token!==r.session_id_token)throw new Error('EDGE_SESSION_MISMATCH');
  if(r.cdp!=='http://127.0.0.1:9338')throw new Error('EDGE_LOCALHOST_ONLY');
  // Site compatibility can change navigator.userAgent. The verified local
  // process and CDP product identify the actual browser, not page JavaScript.
  if(!Number.isInteger(r.pid)||!r.profile)throw new Error('INVALID_BROWSER_RUNTIME');
  const identityScript = '$c=$env:VIDEO_DIRECTOR_EDGE_RUNTIME|ConvertFrom-Json; $p=Get-CimInstance Win32_Process -Filter "ProcessId=$($c.pid)"; $l=@(Get-NetTCPConnection -State Listen -LocalPort 9338 -ErrorAction Stop); if(!$p -or $p.ExecutablePath -ne $c.executable -or !$p.CommandLine.Contains($c.profile) -or $l.Count -ne 1 -or $l[0].LocalAddress -ne "127.0.0.1" -or $l[0].OwningProcess -ne $c.pid){throw "EDGE_PROCESS_OR_LISTENER_MISMATCH"}; @{pid=$p.ProcessId;executable=$p.ExecutablePath;session_id=$p.SessionId;listener=$l[0].LocalAddress}|ConvertTo-Json -Compress';
  let identity;
  try {identity=JSON.parse(execFileSync('powershell.exe',['-NoProfile','-NonInteractive','-Command',identityScript],{encoding:'utf8',timeout:10000,env:{...process.env,VIDEO_DIRECTOR_EDGE_RUNTIME:JSON.stringify(r)}}));}
  catch {h.status='BLOCKED';h.error={message:'EDGE_SESSION_INTERRUPTED_NO_RETRY',at:new Date().toISOString()};h.checkpoint='human_required_no_browser_retry';write(handoffPath,h);throw new Error(h.error.message);}
  if(!identity.executable.toLowerCase().endsWith('\\microsoft\\edge\\application\\msedge.exe'))throw new Error('MICROSOFT_EDGE_REQUIRED');
  const sameTargetResume=opts['resume-same-target']==='true';
  if(command==='takeover') {
    if(opts.origin!=='human_user'||!opts['human-message']||(opts['human-message']!=='接管'&&!sameTargetResume))throw new Error('REAL_HUMAN_TAKEOVER_REQUIRED');
    if(sameTargetResume&&(!h.target?.id||!h.human_handoff))throw new Error('PREVIOUS_HUMAN_TARGET_REQUIRED');
    if(h.status==='BLOCKED'&&h.human_handoff&&(!Number.isFinite(Date.parse(opts['received-at']))||Date.parse(opts['received-at'])<=Date.parse(h.error.at)))throw new Error('FRESH_HUMAN_HANDOFF_REQUIRED_AFTER_BLOCK');
    if(opts['received-at'])h.human_handoff=null;
    h.human_handoff??={origin:'human_user',message:'接管',statement:opts['human-message'],intent:sameTargetResume?'EXPLICIT_HUMAN_RESUME_SAME_TARGET':'TAKEOVER',at:new Date().toISOString()};
  } else if(command==='skip-ad') {
    if(opts.origin!=='human_user'||!opts['human-message']||!h.human_handoff||!h.target?.id)throw new Error('EXPLICIT_HUMAN_AD_SKIP_REQUIRED');
    if(h.status!=='ACTIVE'&&h.error?.message!=='ADVERTISEMENT_NOT_TARGET_CONTENT'&&h.error?.message!=='NORMAL_AD_NO_SKIP_OR_NOT_FINISHED_STOP'&&!(h.error?.message==='PLAYER_NOT_READY_NO_RETRY'&&h.last_observation?.ad_active&&h.audit.some(x=>x.action==='normal_visible_skip_ad_click')))throw new Error('ONLY_NORMAL_AD_BLOCK_MAY_RESUME');
  } else if(command!=='control'||h.status!=='ACTIVE'||h.human_handoff?.message!=='接管')throw new Error('HUMAN_HANDOFF_REQUIRED');
  let ws;let index=0;const pending=new Map();let fault=null;
  function block(error) {
    if(fault)return;fault=String(error?.message||error);
    h.status='BLOCKED';h.error={message:fault,at:new Date().toISOString()};h.checkpoint='human_required_no_browser_retry';
    h.audit??=[];h.audit.push({at:new Date().toISOString(),action:'browser_stopped',error:fault});write(handoffPath,h);
  }
  function call(method,params={}) {
    if(fault)return Promise.reject(new Error(fault));
    const id=++index;
    const promise=new Promise((resolve,reject)=>{const timer=setTimeout(()=>{pending.delete(id);block('CDP_TIMEOUT_NO_RETRY');reject(new Error(fault));},10000);pending.set(id,{resolve,reject,timer});});
    ws.send(JSON.stringify({id,method,params}));return promise;
  }
  async function inspect(allowSeeking=false,allowNormalAd=false,readyUntil=Date.now()+1500,readinessTransition=null) {
    const guard=`(${matchesSource.toString()})(location.href,${JSON.stringify(manifest.source_url)},${JSON.stringify(manifest.identity.video_id)})`;
    const result=await call('Runtime.evaluate',{expression:`JSON.stringify(${guard}?${PLAYER}:{url:location.href})`,returnByValue:true});
    if(result.exceptionDetails)throw new Error('PLAYER_INSPECTION_FAILED');
    const value=JSON.parse(result.result.value);
    if(readinessTransition)value.readiness_transition=readinessTransition;
    if(Number.isFinite(expectedDuration)&&expectedDuration>0&&Number.isFinite(value.video?.duration)&&Math.abs(value.video.duration-expectedDuration)>3){
      value.ad_active=true;
      value.ad_evidence={...value.ad_evidence,content_duration_mismatch:true,expected_content_duration:expectedDuration};
    }
    h.last_observation=value;
    if(!matchesSource(value.url,manifest.source_url,manifest.identity.video_id))throw new Error('TARGET_URL_CHANGED_NO_RETRY');
    if(value.platform_block)throw new Error('PLATFORM_VERIFICATION_REQUIRED_NO_RETRY');
    if(value.ad_active&&!allowNormalAd)throw new Error('ADVERTISEMENT_NOT_TARGET_CONTENT');
    if(value.video_id && value.video_id!==manifest.identity.video_id)throw new Error('PLAYER_VIDEO_ID_MISMATCH');
    if(value.video?.protected||value.diagnostics?.videos?.some(v=>v.protected))throw new Error('PROTECTED_MEDIA_NO_CAPTURE');
    if(!value.video) {
      if(allowNormalAd&&value.ad_active)return value; // UI skip only; never capture missing media.
      if(Date.now()<readyUntil){const transition=readinessTransition||{first_observed_at:value.observed_at,first_video:value.video,first_diagnostics:value.diagnostics};await new Promise(x=>setTimeout(x,150));return inspect(allowSeeking,allowNormalAd,readyUntil,transition);}
      throw new Error('PLAYER_NOT_READY_NO_RETRY');
    }
    if(value.video.error)throw new Error('PLAYER_NOT_READY_NO_RETRY');
    if(value.video.playbackRate!==1)throw new Error('PLAYBACK_RATE_MUST_BE_ONE');
    if(!allowSeeking&&!playerReady(value.video)) {
      // YouTube may empty its content element while mounting normal ad UI.
      // Observe within this same verified connection; never navigate/reconnect.
      // Every sample still checks source, challenge, ad, DRM and playback rate.
      if(Date.now()<readyUntil){const transition=readinessTransition||{first_observed_at:value.observed_at,first_video:value.video,first_diagnostics:value.diagnostics};await new Promise(x=>setTimeout(x,150));return inspect(allowSeeking,allowNormalAd,readyUntil,transition);}
      throw new Error('PLAYER_NOT_READY_NO_RETRY');
    }
    return value;
  }
  try {
    const version=await fetch(r.cdp+'/json/version',{signal:AbortSignal.timeout(5000)}).then(x=>x.json());
    if(!/^Edg\//.test(version.Browser))throw new Error('MICROSOFT_EDGE_REQUIRED');
    h.browser_identity={...identity,product:version.Browser};
    const pages=await fetch(r.cdp+'/json/list',{signal:AbortSignal.timeout(5000)}).then(x=>x.json());
    const allowed=pages.filter(x=>x.type==='page'&&matchesSource(x.url,manifest.source_url,manifest.identity.video_id));
    if(allowed.length!==1)throw new Error('SPECIFIED_EDGE_TAB_NOT_UNIQUE_OR_NOT_PRESENT');
    const target=allowed[0];
    if((command==='control'||sameTargetResume||command==='skip-ad')&&target.id!==h.target?.id)throw new Error('TARGET_TAB_CHANGED_REQUIRE_NEW_HUMAN_HANDOFF');
    if(!target.webSocketDebuggerUrl.startsWith('ws://127.0.0.1:9338/'))throw new Error('CDP_WEBSOCKET_NOT_LOCALHOST');
    ws=new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('CDP_CONNECT_TIMEOUT')),5000);ws.onopen=()=>{clearTimeout(timer);resolve();};ws.onerror=()=>{clearTimeout(timer);reject(new Error('CDP_CONNECTION_INTERRUPTED'));};});
    ws.onmessage=e=>{const m=JSON.parse(e.data),p=pending.get(m.id);if(p){clearTimeout(p.timer);pending.delete(m.id);m.error?p.reject(new Error(JSON.stringify(m.error))):p.resolve(m.result);}
      if(m.method==='Page.frameNavigated'&&!m.params.frame.parentId&&!matchesSource(m.params.frame.url,manifest.source_url,manifest.identity.video_id))block('PAGE_NAVIGATION_DETECTED_STOP');};
    ws.onclose=()=>{if(pending.size){block('CDP_CONNECTION_INTERRUPTED');for(const p of pending.values()){clearTimeout(p.timer);p.reject(new Error(fault));}pending.clear();}};
    const sourceGuard=`(${matchesSource.toString()})(location.href,${JSON.stringify(manifest.source_url)},${JSON.stringify(manifest.identity.video_id)})`;
    if(command==='skip-ad') {
      const ui=await call('Runtime.evaluate',{expression:`(() => {if(!${sourceGuard})throw Error("TARGET_CHANGED");if(/异常流量|unusual traffic|confirm you.?re not a bot|人机验证|确认您不是机器人/.test(document.body?.innerText||""))throw Error("PLATFORM_VERIFICATION_REQUIRED");window.scrollTo({top:0,left:0,behavior:"instant"});return true;})()`,returnByValue:true,userGesture:true});
      if(ui.exceptionDetails)throw new Error('AD_UI_SOURCE_OR_PLATFORM_GUARD_FAILED');
    }
    const observed=await inspect(command==='skip-ad',command==='skip-ad');
    if(command==='skip-ad') {
      // A normal ad is not a CAPTCHA/traffic/DRM exception. Only click the
      // platform's visible, enabled Skip button; never change ad media/URLs.
      const deadline=Date.now()+60000;let clicked=false;let lastClick=0;let clicks=0;let current=observed;
      while((current.ad_active||!playerReady(current.video))&&Date.now()<deadline) {
        if(current.ad_active&&clicks<3&&Date.now()-lastClick>3000) {
          const response=await call('Runtime.evaluate',{expression:`(() => {if(!${sourceGuard})throw Error("TARGET_CHANGED");const p=document.querySelector("#movie_player");if(!p)return {clicked:false};const buttons=[...p.querySelectorAll(${JSON.stringify(SKIP_BUTTON_SELECTOR)})];const b=buttons.find(e=>/跳过|跳過|Skip/i.test((e.innerText||"")+" "+(e.getAttribute("aria-label")||""))&&e.getBoundingClientRect().width>0&&e.getBoundingClientRect().height>0&&!e.disabled);if(!b)return {clicked:false};const label=(b.innerText||b.getAttribute("aria-label")||"").trim();const r=b.getBoundingClientRect();const style=getComputedStyle(b);const x=r.left+r.width/2,y=r.top+r.height/2;if(x<0||y<0||x>=innerWidth||y>=innerHeight||style.visibility!=="visible"||Number(style.opacity)===0)return {clicked:false};return {clicked:true,label,button_class:b.className,x,y};})()`,returnByValue:true,userGesture:true});
          if(response.exceptionDetails)throw new Error('NORMAL_AD_SKIP_UI_FAILED');
          if(response.result.value.clicked){const {x,y}=response.result.value;await call('Input.dispatchMouseEvent',{type:'mousePressed',x,y,button:'left',clickCount:1});await call('Input.dispatchMouseEvent',{type:'mouseReleased',x,y,button:'left',clickCount:1});clicked=true;lastClick=Date.now();clicks++;h.audit.push({at:new Date().toISOString(),action:'normal_visible_skip_ad_click',evidence:{...response.result.value,method:'TRUSTED_POINTER_ON_VISIBLE_SKIP_BUTTON'}});}
        }
        await new Promise(x=>setTimeout(x,500));current=await inspect(true,true);
      }
      if(current.ad_active||!playerReady(current.video))throw new Error('NORMAL_AD_NO_SKIP_OR_NOT_FINISHED_STOP');
      await call('Runtime.evaluate',{expression:'('+SELECT_VIDEO+')().pause()',userGesture:true});current=await inspect();
      h.permissions??={};h.permissions.normal_visible_ad_skip={origin:'human_user',statement:opts['human-message'],at:new Date().toISOString(),scope:'Stop capture first; normal visible Skip Ad UI only; same tab only.'};
      h.status='ACTIVE';h.error=null;h.checkpoint='normal_ad_finished_same_target';
      h.audit.push({at:new Date().toISOString(),action:'normal_ad_finished',skip_button_clicked:clicked});write(handoffPath,h);
      console.log(JSON.stringify({status:h.status,target_id:target.id,skip_button_clicked:clicked,player:current.video}));return;
    }
    if(command==='takeover') {
      h.status='ACTIVE';h.error=null;h.target={id:target.id,url:observed.url,title:observed.title,video_id:manifest.identity.video_id};
      h.checkpoint='edge_human_handoff_verified';h.audit??=[];h.audit.push({at:new Date().toISOString(),action:'human_takeover_verified'});write(handoffPath,h);
      console.log(JSON.stringify({status:h.status,target:h.target,player:observed.video,window:await call('Browser.getWindowForTarget')}));return;
    }
    const actions=read(opts.actions);for(const a of actions)validateOperation(a);
    await call('Page.enable');
    for(const action of actions) {
      const before=await inspect();let result;
      const v='('+SELECT_VIDEO+')()';
      if(action.op==='observe')result=before;
      if(action.op==='seek') {
        if(action.seconds>=before.video.duration)throw new Error('SEEK_OUT_OF_RANGE');
        await call('Runtime.evaluate',{expression:`${v}.pause();${v}.currentTime=${action.seconds};`,userGesture:true});
        const until=Date.now()+10000;do{await new Promise(x=>setTimeout(x,150));result=await inspect(true);if(!result.video.seeking&&result.video.readyState>=2&&result.video.width&&Math.abs(result.video.currentTime-action.seconds)<0.15)break;}while(Date.now()<until);
        if(result.video.seeking||result.video.readyState<2||!result.video.width||Math.abs(result.video.currentTime-action.seconds)>=0.15)throw new Error('SEEK_NOT_CONFIRMED_NO_RETRY');
      }
      if(action.op==='play') {
        const played=await call('Runtime.evaluate',{expression:`${v}.loop=false;${v}.play()`,awaitPromise:true,userGesture:true});
        if(played.exceptionDetails)throw new Error('PLAYER_PLAY_REJECTED');result=await inspect();
      }
      if(action.op==='pause') {await call('Runtime.evaluate',{expression:`${v}.pause()`,userGesture:true});result=await inspect();}
      if(action.op==='window') result=await call('Browser.getWindowForTarget');
      if(action.op==='background') {
        const exit=await call('Runtime.evaluate',{expression:'document.fullscreenElement?document.exitFullscreen():true',awaitPromise:true,userGesture:true});
        if(exit.exceptionDetails)throw new Error('EXIT_FULLSCREEN_FAILED');
        const w=await call('Browser.getWindowForTarget');
        await call('Browser.setWindowBounds',{windowId:w.windowId,bounds:{windowState:'normal'}});
        if(action.width||action.height)await call('Browser.setWindowBounds',{windowId:w.windowId,bounds:{width:action.width,height:action.height}});
        result=await call('Browser.getWindowForTarget');
        const helper=path.join(path.dirname(fileURLToPath(import.meta.url)),'edge-window.py');
        const python=process.env.VIDEO_DIRECTOR_PYTHON || 'python';
        execFileSync(python,[helper,job,'--background'],{timeout:5000,env:{...process.env,PYTHONUTF8:'1'}});
      }
      if(action.op==='theater') {
        const theater=await call('Runtime.evaluate',{expression:'(() => {const page=document.querySelector("ytd-watch-flexy");if(!page?.hasAttribute("theater"))document.querySelector(".ytp-size-button")?.click();return true;})()',userGesture:true});
        if(theater.exceptionDetails)throw new Error('THEATER_MODE_FAILED');result=await inspect();
      }
      if(action.op==='player-layout') {
        await call('Runtime.evaluate',{expression:'window.scrollTo({top:0,left:0,behavior:"instant"})',userGesture:true});
        result=await inspect();
      }
      if(action.op==='captions-off') {
        await call('Runtime.evaluate',{expression:'(() => {const candidates=[...document.querySelectorAll(".ytp-subtitles-button")];const b=candidates.find(e=>e.getBoundingClientRect().y>=0&&e.getBoundingClientRect().y<innerHeight);if(b?.getAttribute("aria-pressed")==="true")b.click();return true;})()',userGesture:true});result=await inspect();
      }
      if(action.op==='quality') {
        // Normal settings menu clicks only. Do not use media APIs, URLs or
        // hidden quality overrides. A missing menu/choice stops this session.
        const ui = async expression => {
          const response=await call('Runtime.evaluate',{expression,returnByValue:true,userGesture:true});
          if(response.exceptionDetails)throw new Error('QUALITY_MENU_UI_FAILED_NO_RETRY');
          return response.result.value;
        };
        await ui('(() => {const b=document.querySelector(".ytp-settings-button");if(!b)throw Error("SETTINGS_BUTTON_MISSING");if(b.getAttribute("aria-expanded")!=="true")b.click();return true;})()');
        await new Promise(x=>setTimeout(x,200));await inspect();
        await ui('(() => {const rows=[...document.querySelectorAll(".ytp-settings-menu .ytp-menuitem")];const row=rows.find(e=>/^(Quality|画质|畫質)$/.test(e.querySelector(".ytp-menuitem-label")?.innerText?.trim()||""));if(!row)throw Error("QUALITY_ROW_MISSING");row.click();return true;})()');
        await new Promise(x=>setTimeout(x,200));await inspect();
        const selection=await ui('(() => {const rows=[...document.querySelectorAll(".ytp-settings-menu .ytp-menuitem")];const items=rows.map(e=>e.innerText.trim());const row=rows.find(e=>/^1080p(?:\\s|$)/.test(e.innerText.trim())&&!/premium|高级|高級/i.test(e.innerText));if(!row)throw Error("STANDARD_1080P_NOT_AVAILABLE");const selected=row.innerText.trim();row.click();return {items,selected,mechanism:"NORMAL_PLAYER_SETTINGS_UI"};})()');
        await new Promise(x=>setTimeout(x,700));
        result={selection,player:await inspect(true),verification:'Selection alone is not proof of decoded 1080p; verify after playback.'};
      }
      if(action.op==='screenshot') {const shot=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});fs.writeFileSync(action.imagePath,Buffer.from(shot.data,'base64'));result={imagePath:action.imagePath};}
      if(action.op==='transcript') {
        if(action.openPanel) {
          const opened=await call('Runtime.evaluate',{expression:'('+openTranscriptPanel.toString()+')()',returnByValue:true,userGesture:true});
          if(opened.exceptionDetails)throw new Error('NORMAL_TRANSCRIPT_PANEL_OPEN_FAILED');
          h.audit.push({at:new Date().toISOString(),action:'transcript_panel_ui',...opened.result.value});
          await new Promise(resolve=>setTimeout(resolve,300));await inspect();
        }
        const text=await call('Runtime.evaluate',{expression:'JSON.stringify(('+readTranscriptSegments.toString()+')(document))',returnByValue:true});
        if(text.exceptionDetails)throw new Error('TRANSCRIPT_EXTRACTION_FAILED');
        result=JSON.parse(text.result.value);
        if(action.diagnosticsPath) {
          const diagnostics=await call('Runtime.evaluate',{expression:'JSON.stringify(('+transcriptPanelDiagnostics.toString()+')())',returnByValue:true});
          if(diagnostics.exceptionDetails)throw new Error('TRANSCRIPT_DIAGNOSTICS_FAILED');
          write(action.diagnosticsPath,{source_url:manifest.source_url,video_id:manifest.identity.video_id,observed_at:new Date().toISOString(),...JSON.parse(diagnostics.result.value)});
        }
      }
      if(action.op==='monitor') {
        validateCaptureObservation(before);
        result={observations:[before]};const until=Date.now()+action.seconds*1000;
        while(Date.now()<until){await new Promise(x=>setTimeout(x,250));const observation=await inspect();result.observations.push(observation);validateCaptureObservation(observation);}
      }
      if(fault)throw new Error(fault);
      h.checkpoint='edge_'+action.op+'_completed';h.last_observation=await inspect();
      if(action.op==='monitor')validateCaptureObservation(h.last_observation);
      h.audit.push({at:new Date().toISOString(),action:action.op,source_time:h.last_observation.video.currentTime});write(handoffPath,h);
      const output={before:before.observed_at,after:new Date().toISOString(),op:action.op,result};
      if(action.savePath)write(action.savePath,output);
      console.log(JSON.stringify(action.op==='monitor'?{...output,result:{observations:result.observations.length,first:result.observations[0].video.currentTime,last:result.observations.at(-1).video.currentTime}}:output));
    }
  } catch(error) {block(error);throw error;} finally {if(ws)ws.close();}
}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href)run().catch(e=>{console.error(e.message);process.exitCode=1;});
