"use strict";
const $=q=>document.querySelector(q);
const ui=id=>document.getElementById(id);
const create=(tag,text,cls)=>{
  const el=document.createElement(tag);
  if(text!=null) el.textContent=text;
  if(cls)el.className=cls;
  return el;
};
function button(label,fn,cls){
  const el=create("button",label,cls);
  el.type="button";
  el.onclick=()=>Promise.resolve(fn(el)).catch(error);
  return el;
}
let toastTimer;
function toast(msg,undo,action="Отменить"){
  const t=ui("toast");t.replaceChildren(msg);t.hidden=false;
  if(undo)t.append(button(action,async()=>{t.hidden=true;await undo()}));
  clearTimeout(toastTimer);toastTimer=setTimeout(()=>t.hidden=true,4200);
}
function error(e){
  if(e.name==="AbortError")return;
  if(e.status===409&&news){
    toast("Публикация или оценка изменилась. Обнови ленту.");
    return;
  }
  if(e.status===401){sessionStorage.removeItem("session");location.reload();return}
  toast(e.status===507?"Мало места. Сбор временно остановлен.":"Не удалось загрузить данные. Повтори попытку.");
}
let session=portal.enabled?null:sessionStorage.getItem("session"),canEnroll=false;
async function api(path,body,image=false){
  const headers={};
  if(session)headers.Authorization="Bearer "+session;
  const options={headers,cache:"no-store"};
  if(path==="/api/decision"||path==="/api/pilot/time"||path==="/api/feed/control"&&body?.action==="incomplete")options.keepalive=true;
  const recheck=portal.enabled&&portal.authorize(options,path);
  if(body!==undefined){options.method="POST";headers["Content-Type"]="application/json";options.body=JSON.stringify(body)}
  const resp=await fetch(path,options);
  if(!resp.ok){
    if(resp.status===401&&recheck){
      recheck();
      throw new DOMException("Window verification required","AbortError");
    }
    const detail=await resp.json().catch(()=>({}));
    throw Object.assign(new Error(typeof detail.detail==="string"&&resp.status===409?detail.detail:"Request failed"),
      {status:resp.status,detail:detail.detail});
  }
  return image?resp.blob():resp.json();
}
let generation=-1,qrUrl="",entered=false,polling=false,pollTimer;
function authState(title,text,step){
  ui("headline").textContent=title;
  ui("state").textContent=text;
  ui("code").hidden=ui("steps").hidden=step!=="qr";
  const pwd=ui("password");
  if(step==="password"&&pwd.hidden){pwd.hidden=false;ui("secret").focus()}
  if(step!=="password"){pwd.hidden=true;ui("secret").value=""}
  ui("retry").hidden=step!=="retry";
  if(step!=="qr"&&qrUrl){URL.revokeObjectURL(qrUrl);qrUrl="";generation=-1;$("#code img").removeAttribute("src")}
}
async function poll(){
  if(polling)return;
  polling=true;clearTimeout(pollTimer);
  try{
    const version=sourceVersion;
    const a=await api("/api/auth");
    canEnroll=!!a.protection;
    if(a.state==="ready"){
      if(version===sourceVersion&&!pendingWrites.size&&updateSources(a.sources)&&news){
        if(!pilotStatus?.signal||!a.sources)switchView(true,true).catch(error);
        else checkFeed(epoch);
      }
      ui("connection").textContent=a.connection==="Ready"?"":"Обновление…";
      if(!entered){
        entered=true;authState("Telegram подключён","");
        ui("auth").hidden=true;ui("workspace").hidden=$("nav").hidden=ui("appearance").hidden=false;
        await switchView(feedMode==="review");
      }
    }else{
      if(entered){location.reload();return}
      if(a.state==="available"){
        authState("Вход в Telegram","Получаем QR-код…");await api("/api/auth/qr",{});
      }else if(a.state==="qr"){
        if(generation!==a.generation){
          const data=await api("/api/auth/image?generation="+a.generation,undefined,true);
          if(qrUrl)URL.revokeObjectURL(qrUrl);
          qrUrl=URL.createObjectURL(data);$("#code img").src=qrUrl;generation=a.generation;
        }
        authState("Вход в Telegram","Код обновляется автоматически.","qr");
      }else if(a.state==="password"){
        if(ui("password").hidden)authState("Двухэтапная проверка","Введи пароль только в этом окне.","password");
      }else if(a.state==="mismatch"){
        authState("Другой аккаунт","Этот клиент уже связан с другим аккаунтом.");
      }else if(["starting","connecting"].includes(a.state)){
        authState("Подключение Telegram","Проверяем сессию…");
      }else authState("Telegram недоступен","Проверь подключение сервиса.","retry");
    }
  }catch(e){
    if(e.status===401)return error(e);
    if(entered)ui("connection").textContent="Нет связи";
    else authState("Нет связи с Telegram","Проверь, запущен ли News Hub Worker.","retry");
  }finally{polling=false;pollTimer=setTimeout(poll,entered?15000:2000)}
}
ui("retry").onclick=poll;
ui("password").onsubmit=async e=>{
  e.preventDefault();
  const input=ui("secret"),pw=input.value;input.value="";
  const submit=$("#password button");submit.disabled=true;
  try{await api("/api/auth/password",{password:pw});await poll()}
  catch(e){ui("state").textContent=e.status===400?"Неверный пароль. Попробуй ещё раз.":"Не удалось войти. Повтори позже.";input.focus()}
  finally{submit.disabled=false}
};
async function boot(){
  if(portal.enabled)return portal.begin(poll);
  const grant=new URLSearchParams(location.hash.slice(1)).get("ticket");
  history.replaceState(null,"","/");
  if(grant){
    try{session=(await api("/session",{ticket:grant})).session;sessionStorage.setItem("session",session)}
    catch{session=null}
  }
  if(!session){authState("Unofficial Telegram Hub","Открой ярлык Telegram Hub на своём компьютере, чтобы начать защищённый сеанс.");return}
  await poll();
}
const sc=ui("scroll"),posts=ui("posts"),historyPanel=ui("history");
let folder="main",directory,chat=null,news=false,epoch=0,loading=false,end=false,topEnd=false,gap=false;
let afterStalled=false;
let redraw=0,settle=0,viewTimer=0,lastSeen=new Set(),marked=new Set();
function setUnread(b,c){
  let counter=b.querySelector("em");
  if(!counter&&(c.unread||c.marked)){counter=create("em");b.append(counter)}
  if(counter){
    if(c.unread||c.marked)setText(counter,c.unread?String(c.unread):"•");
    else counter.remove();
  }
  const when=b.querySelector("time")?.title;
  const unit=c.forum?"тем":"сообщений";
  b.setAttribute("aria-label",chatName(c)+(when?", "+when:"")+(c.unread?", непрочитанных "+unit+" "+c.unread:c.marked?", отмечено непрочитанным":""));
}
function folderButton(key,name){
  const b=button("",()=>{
    cancelRowTap();hideTopics();folder=key;ui("search").value="";
    if(mobileFolders.matches)b.scrollIntoView({inline:"nearest",block:"nearest"});
    return refresh();
  });
  b.dataset.folder=key;b.dataset.name=name;
  const icon=create("span",null,"folderIcon");
  icon.innerHTML='<svg viewBox="0 0 32 28" aria-hidden="true"><path d="M1 6q0-4 4-4h7l4 4h11q4 0 4 4v12q0 4-4 4H5q-4 0-4-4Z"/></svg>';
  icon.append(create("span",null,"folderCount"));b.append(icon,create("span",name));
  return b;
}
function folderCounts(counts){
  for(const b of ui("folders").children){
    const count=counts?.[b.dataset.folder]||0;
    const badge=b.querySelector(".folderCount");
    badge.hidden=!count;setText(badge,count?String(count):"");
    b.setAttribute("aria-label",b.dataset.name+(count?", непрочитанных чатов "+count:""));
  }
}
let watching=false;
async function watchUnread(){
  if(watching||news||document.hidden||directory?.readRevision==null)return;
  watching=true;
  let delay=50;
  try{
    const d=directory;
    const delta=await api("/api/unread?after="+d.readRevision+"&folder="+encodeURIComponent(d.folder));
    if(d!==directory||news||delta.readRevision==null)return;
    d.readRevision=delta.readRevision;
    if(delta.feedRevision!=null)d.feedRevision=delta.feedRevision;
    if(!delta.counts)return;
    d.counts=delta.counts;
    if(delta.nextChannels)d.nextChannels=delta.nextChannels;
    folderCounts(delta.counts);
    for(const c of d.chats){
      if(!Object.hasOwn(delta.changed,c.id))continue;
      c.deltaRevision=d.readRevision;
      openings.delete(c.id);
      if(delta.topicPages?.[c.id])c.topicPage=delta.topicPages[c.id];
      c.unread=delta.changed[c.id];
      if(delta.marked)c.marked=delta.marked[c.id];
      if(delta.latest?.[c.id])Object.assign(c,delta.latest[c.id]);
      if(delta.topics?.[c.id]){
        c.topicUnread=delta.topics[c.id];
        syncTopics(c);
      }
      if(chat?.id===c.id)chat.unread=c.unread;
      const b=ui("chats").querySelector('[data-cid="'+c.id+'"]');
      if(b)chatRow(b,c);
    }
    syncNextChannel(delta.latest?.[chat?.id]);
  }catch{delay=2200}
  finally{watching=false;setTimeout(watchUnread,delay)}
}
function setText(el,text){
  if(el.textContent!==text)el.textContent=text;
}
const clockFormat=new Intl.DateTimeFormat("ru-RU",{hour:"2-digit",minute:"2-digit"});
const shortDate=new Intl.DateTimeFormat("ru-RU",{day:"2-digit",month:"2-digit"});
function lastMessageTime(b,stamp){
  let el=b.querySelector("time");
  if(!stamp){el?.remove();return}
  if(!el){el=create("time");b.append(el)}
  const date=new Date(stamp*1000);
  const today=date.toDateString()===new Date().toDateString();
  if(el.stamp===stamp&&el.today===today)return;
  el.stamp=stamp;el.today=today;
  el.dateTime=date.toISOString();
  el.title=date.toLocaleString("ru-RU");
  setText(el,(today?clockFormat:shortDate).format(date));
}
// Only summaries and short read-only channel pages. Opening a chat is a separate POST.
const openings=new Map(),readingAll=new Set();
let warmingRows=0,warmTimer=0,hoverTimer=0;
function opening(c){
  const entry=openings.get(c.id);
  if(entry&&entry.until>performance.now()&&entry.date===c.date&&entry.unread===c.unread&&
     !c.protected&&entry.forum===!!c.forum)return entry;
  openings.delete(c.id);
}
function warmRow(c){
  if(document.hidden||news||warmingRows>=2||opening(c)||c.protected||readingAll.has(c.id))return;
  if(c.forum?c.topicPage:!c.channel||chat?.id===c.id)return;
  const slot={date:c.date,unread:c.unread,forum:!!c.forum,until:performance.now()+10000};
  if(openings.size>=6)openings.delete(openings.keys().next().value);
  openings.set(c.id,slot);warmingRows++;
  const discard=()=>{if(openings.get(c.id)===slot)openings.delete(c.id)};
  setTimeout(expireOpening,10000,c.id,slot.until);
  slot.request=api(c.forum?"/api/topics/"+c.id+"?query=&cursor=":"/api/preview/"+c.id)
    .then(data=>{
      if(!(c.forum?data.topics:data.messages)?.length||data.gap){discard();return null}
      slot.page=data;return data;
    }).catch(()=>{discard();return null}).finally(()=>warmingRows--);
}
function expireOpening(id,until){
  if(openings.get(id)?.until===until)openings.delete(id);
}
function warmNearby(){
  clearTimeout(warmTimer);
  warmTimer=setTimeout(()=>{
    if(news||document.hidden||forum||chat&&mobileFolders.matches||navigator.connection?.saveData)return;
    const rows=[],top=chatList.scrollTop,bottom=top+chatList.clientHeight;
    // Rows have a uniform height. Only inspect visible candidates, even after a long scroll.
    const height=chatList.firstElementChild?.offsetHeight;
    if(!height)return;
    for(let i=Math.floor(top/height);i<chatList.children.length&&i*height<bottom;i++){
      const row=chatList.children[i];
      if(row.chat)rows.push(row);
    }
    if(scrollDirection<0)rows.reverse();
    const candidates=rows.map(row=>row.chat).filter(c=>c.channel&&!c.protected&&chat?.id!==c.id);
    for(const c of candidates.slice(0,2))warmRow(c);
  },260);
}
function lastChannelPost(){
  const last=posts.lastElementChild;
  return last?.dataset.mid?last:last?.previousElementSibling;
}
async function jumpToPost(id,through){
  jumping=true;jumpButton.disabled=true;
  clearTimeout(viewTimer);viewTimer=0;sweep=null;
  if(loading)await activePage;
  if(id!==epoch||!firstReady)return false;
  const find=()=>posts.querySelector('[data-mid="'+through+'"]');
  if(through&&!find())await page("tail",through);
  if(id!==epoch)return false;
  const last=find();
  if(through&&!last)throw Error();
  // A newer post may have arrived while the previous history page was loading.
  const newer=last?.nextElementSibling?.dataset.mid;
  sc.scrollTop=newer?last.offsetTop+last.offsetHeight-sc.clientHeight:sc.scrollHeight;
  lastScroll=sc.scrollTop;sweep=null;
  jumpBoundary=BigInt(through||0);
  syncJump();
  return true;
}
async function readDialog(c,jump=false){
  if(readingAll.has(c.id))return;
  const id=epoch;
  const move=jump&&chat?.id===c.id&&!news;
  const known=move?chat.lastMid:c.lastMid;
  const mounted=move?lastChannelPost()?.dataset.mid:null;
  const target=BigInt(mounted||0)>BigInt(known||0)?mounted:known;
  const through=jump&&Number(target)>0?target:null;
  // An empty channel has no post to acknowledge. A later getChat could already
  // include a new post, so never issue an unbounded read for this gesture.
  if(jump&&!through)return;
  readingAll.add(c.id);openings.delete(c.id);
  try{
    if(move&&!await jumpToPost(id,through))return;
    const scope=c.forum?"?scope=forum":c.channel?(through?"?through="+through:""):"?scope=chat";
    const result=await writeFeed("/api/read-all/"+c.id+scope,{});
    if(id===epoch&&chat?.id===c.id&&!c.forum){
      readThrough=Math.max(readThrough,Number(result.boundary||0));
      if(gap)ui("desc").textContent=c.channel?"Канал · оценки видны только тебе":c.group?"Группа":"Чат";
      gap=false;ui("readHere")?.remove();
    }
  }catch{
    if(id===epoch)toast(c.forum?"Не удалось прочитать все темы. Повтори попытку.":"Не удалось отметить чат прочитанным. Повтори попытку.");
  }finally{
    readingAll.delete(c.id);
    if(move&&id===epoch){
      jumping=false;jumpButton.disabled=false;
      syncNextChannel();schedule();
    }
    if(id===epoch&&!news)refresh().catch(error);
  }
}
let tapRow=null;
function cancelRowTap(){
  clearTimeout(tapRow?.timer);tapRow=null;
}
function activateRow(b,e){
  const c=b.chat;
  const again=tapRow?.button===b;
  cancelRowTap();
  if(c.channel&&e.detail>0&&mobileFolders.matches){
    // The list disappears on narrow screens. Keep the target under the second tap.
    if(again){
      if(!e.ctrlKey&&!e.metaKey&&!e.shiftKey&&!e.altKey)readDialog(c,true);
      return;
    }
    warmRow(c);
    tapRow={button:b,timer:setTimeout(()=>{
      tapRow=null;
      if(b.isConnected&&!news)openChat(b.chat).catch(error);
    },240)};
    return;
  }
  if(c.channel&&(e.detail>1||chat?.id===c.id&&!news&&!forum&&(firstReady||loading)))return;
  openChat(c).catch(error);
}
function chatRow(b,c){
  if(!b){
    b=create("button");b.type="button";
    b.onclick=e=>{if(!contextBox.open)activateRow(b,e)};
    b.setAttribute("aria-haspopup","menu");
    b.setAttribute("aria-keyshortcuts","Shift+F10");
    b.oncontextmenu=e=>{
      if(e.shiftKey)return;
      e.preventDefault();
      if(hold?.el===b){showHeldMessage();return}
      if(e.pointerType!=="touch")openChatMenu(b,e.clientX||e.clientY?e:null);
    };
    b.onkeydown=e=>{
      if(e.key==="ContextMenu"||(e.key==="F10"&&e.shiftKey)){
        e.preventDefault();openChatMenu(b);
      }
    };
    b.ondblclick=e=>{
      if(b.chat.channel&&!mobileFolders.matches&&e.button===0&&!e.ctrlKey&&!e.metaKey&&!e.shiftKey&&!e.altKey)readDialog(b.chat,true);
    };
    b.onpointerenter=()=>{clearTimeout(hoverTimer);hoverTimer=setTimeout(()=>warmRow(b.chat),75)};
    b.onpointerleave=()=>clearTimeout(hoverTimer);
    b.onfocus=()=>warmRow(b.chat);
    b.dataset.cid=c.id;
    b.append(portrait(c,true),create("b"),create("small"));
  }else if(c.avatar!==b.chat.avatar||c.name!==b.chat.name||c.saved!==b.chat.saved||
           (c.avatar&&!b.querySelector(".avatar img"))){
    clearPhotos(b);
    b.firstElementChild.replaceWith(portrait(c,true));
  }
  b.chat=c;
  b.classList.toggle("selected",chat?.id===c.id);
  b.title=chatName(c)+(c.channel?" · Двойной щелчок — прочитать всё":"");
  setText(b.querySelector("b"),chatName(c));
  setText(b.querySelector("small"),c.forum?"Темы · "+(c.preview||"Обсуждения"):c.preview||(c.channel?"Канал":"Чат"));
  lastMessageTime(b,c.date);
  setUnread(b,c);
  return b;
}
function renderDirectory(){
  if(!directory)return;
  const filter=ui("search").value.toLowerCase();
  const items=directory.chats.filter(c=>(chatName(c)+" "+c.name).toLowerCase().includes(filter));
  // Preserve loaded portraits, focus and scroll while the directory changes in the background.
  const node=ui("chats"),key=JSON.stringify([folder,filter]);
  const same=node.listKey===key,top=same?node.scrollTop:0;
  node.listKey=key;
  const prior=new Map([...node.children].map(b=>[b.dataset.cid,b]));
  let count=Math.min(items.length,same?Math.max(60,prior.size):60);
  let next=node.firstElementChild;
  for(const c of items.slice(0,count)){
    const b=chatRow(prior.get(c.id),c);
    prior.delete(c.id);
    if(b!==next)node.insertBefore(b,next);
    next=b.nextElementSibling;
  }
  for(const b of prior.values()){clearPhotos(b);b.remove()}
  if(!items.length)node.append(create("p",directory.loading?"Загружаем чаты…":folder==="active"?"Первая оценка добавит канал сюда.":"Чаты не найдены","empty"));
  node.scrollTop=top;
  if(items.length&&node.warmedKey!==key){
    node.warmedKey=key;warmNearby();
  }
  node.onscroll=()=>{
    if(count>=items.length||node.scrollHeight-node.scrollTop-node.clientHeight>=node.clientHeight*2)return;
    const chunk=items.slice(count,count+12);
    count+=chunk.length;
    node.append(...chunk.map(c=>chatRow(null,c)));
  };
}
async function refresh(){
  const id=++redraw,version=sourceVersion;
  const key=folder;
  const d=await api("/api/chats?folder="+key);
  d.folder=key;
  if(id!==redraw||news)return;
  if(version===sourceVersion&&!pendingWrites.size)updateSources(d.total);
  if(directory&&directory.readRevision>d.readRevision){
    // A long poll can finish while the compressed directory is still in transit.
    // Merge newer counters and replay the delta for any newly visible chats.
    d.counts=directory.counts;
    d.nextChannels=directory.nextChannels;
    const newer=new Map(directory.chats.filter(c=>c.deltaRevision>d.readRevision).map(c=>[c.id,c]));
    for(const c of d.chats){
      const live=newer.get(c.id);
      if(live)Object.assign(c,{unread:live.unread,marked:live.marked,topicUnread:live.topicUnread,
        topicPage:live.topicPage,date:live.date,lastMid:live.lastMid,preview:live.preview,deltaRevision:live.deltaRevision});
    }
  }
  if(directory?.extendedRevision!=null&&directory.extendedRevision===d.readRevision&&directory.readRevision===d.readRevision){
    d.nextChannels=directory.nextChannels;
    d.extendedRevision=directory.extendedRevision;
  }
  const warmup=!d.loading&&(!directory||directory.loading);
  directory=d;
  syncNextChannel(d.chats.find(c=>c.id===chat?.id)||d.nextChannels?.find(c=>c.id===chat?.id));
  if(forum)syncTopics(d.chats.find(c=>c.id===forum.id));
  directoryVersion=id;
  if(warmup)prepareRecipients()?.catch(()=>{});
  if(!drag)renderFolders();
  else folderCounts(d.counts);
  watchUnread();
  renderDirectory();
  if(d.paused)ui("connection").textContent="Сбор приостановлен · мало места";
  if(d.loading)setTimeout(()=>{if(id===redraw&&!news)refresh().catch(error)},1200);
}
ui("search").oninput=()=>{cancelRowTap();renderDirectory()};
function empty(text){posts.replaceChildren(create("p",text,"empty"))}
function reset(){
  historyPanel.classList.add("instant");
  historyPanel.classList.remove("channel");
  pressedChannel=null;
  cancelPull();
  nextButton.hidden=true;
  jumpButton.hidden=true;jumpButton.disabled=false;
  jumping=false;jumpBoundary=0n;
  cancelRowTap();
  readThrough=0;
  posts.inert=false;scrollIntent=0;lastScroll=0;
  flushActivity();
  activeReferences=[];
  reviewTimingTask=null;
  lastInput=0;
  replyIntent++;
  cancelHold();endSelection(false);
  closeMenu();
  revision=0;
  replyMarkup=null;ui("botKeys").replaceChildren();ui("botKeys").hidden=true;
  firstReady=false;composer.hidden=true;sendContext=null;
  renderDraftReply();
  topic=null;topicButton.hidden=true;heading(null);
  ui("readHere")?.remove();
  stopFeedClock();clearTimeout(feedCheckTimer);clearTimeout(feedPrefetch);feedPrefetch=0;
  readingStarted=false;
  epoch++;loading=false;topEnd=end=gap=afterStalled=false;lastSeen.clear();sweep=null;
  feedObserver.disconnect();onScreen.clear();aheadPage=null;
  ui("toast").hidden=true;
  clearTimeout(settle);clearTimeout(viewTimer);viewTimer=0;
  for(const el of posts.querySelectorAll("video,audio"))unload(el);
  clearPhotos(posts);
  marked=new Set();sentViews=new Set();pilotStatus=null;
  posts.replaceChildren();sc.scrollTop=0;
  ui("toggle").hidden=true;ui("desc").textContent="";
  subscription.hidden=true;
}
let closingChat=null,entering=Promise.resolve(),readingStarted=false;
const pageRequests=new Set();
function requestPage(url){
  const request=api(url);
  pageRequests.add(request);
  return request.finally(()=>pageRequests.delete(request));
}
function enterMode(mode){
  const outstanding=[entering,...pageRequests];
  entering=Promise.allSettled(outstanding).then(()=>api("/api/feed/enter",{mode})).catch(e=>{
    if(e.status!==404&&e.status!==405)throw e;
  });
  return entering;
}
async function switchView(feed,force=false){
  hideTopics();
  if(chat||!epoch){
    // Close the TDLib chat in the background, but order the next open after it.
    closingChat=api("/api/open/0",{}).catch(error);
  }
  rememberPosition();
  reset();
  news=feed;chat=null;const id=epoch;
  retries.clear();
  const enteringMode=enterMode(feed?activeMode():"chat");
  ui("feedBar").hidden=!feed;
  ui("bar").hidden=feed;
  applyWallpaper();
  ui("workspace").classList.toggle("opened",feed);
  ui("workspace").classList.toggle("feed",feed);
  $("aside").hidden=feed;
  ui("topicRail").hidden=!feed||!groupTopics();
  ui("orderTopics").hidden=!groupTopics();
  ui("orderTopics").title=ui("orderTopics").ariaLabel="Темы ленты · "+topicName(feedCategory);
  ui("back").hidden=feed;
  ui("news").classList.toggle("selected",feed);ui("tg").classList.toggle("selected",!feed);
  ui("title").textContent=feed?"Лента":"Telegram";
  if(feed){
    await openTimeline(id,force,enteringMode);
  }else{
    await enteringMode;
    if(id!==epoch)return;
    ui("chats").querySelector(".selected")?.classList.remove("selected");
    empty("Выбери чат слева");
    watchUnread();
    await refresh();
  }
}
ui("news").onclick=()=>{if(!news)switchView(true).catch(error)};
ui("tg").onclick=()=>{if(news)switchView(false).catch(error)};
ui("back").onclick=()=>{
  if(selection){endSelection();return}
  if(chat?.forum&&forum?.id===chat.id){
    pauseVideos();
    ui("workspace").classList.remove("opened");ui("threadBack").focus();
  }else switchView(false).catch(error);
};
let firstReady=false;
async function openChat(c,t=null,chosen=false){
  if(c.forum&&!chosen){browseTopics(c);return}
  if(!c.forum)hideTopics();
  reset();const id=epoch;chat={...c};topic=t;
  historyPanel.classList.toggle("channel",!!c.channel);
  applyWallpaper();
  topicButton.hidden=!c.forum;heading(c);
  subscription.hidden=!c.channel;
  ui("workspace").classList.add("opened");
  ui("title").textContent=t?t.name:chatName(c);
  ui("desc").textContent=t?c.name:c.channel?"Канал · оценки видны только тебе":c.forum?"Все сообщения":c.group?"Группа":"Чат";
  for(const row of ui("chats").children)row.classList.toggle("selected",row.dataset.cid===c.id);
  const warmed=c.channel?opening(c):null;
  openings.delete(c.id);
  function paint(data){
    if(!data||id!==epoch||firstReady||!loading||!data.messages.every(m=>m.source===c.id))return;
    posts.inert=true;
    posts.replaceChildren(...data.messages.map(m=>article(m)));
    positionFirst(data,c);
    posts.previewStart=sc.scrollTop;
  }
  selectTopic();
  const wait=setTimeout(()=>{if(id===epoch&&!posts.childElementCount)empty("Загружаем сообщения…")},320);
  try{
    const ready=page("first");
    if(warmed?.page)paint(warmed.page);
    else if(warmed)warmed.request.then(paint).catch(()=>{});
    await ready;
  }finally{clearTimeout(wait)}
}
function positionFirst(data,c){
  const first=[...posts.querySelectorAll("article[data-mid]")].find(a=>Number(a.dataset.mid)>Number(data.boundary));
  const block=first?.closest(".series")||first;
  const start=block?.previousElementSibling?.classList.contains("day")?block.previousElementSibling:block;
  sc.scrollTop=start&&(data.unread??topic?.unread??c.unread)?start.offsetTop-posts.offsetTop:sc.scrollHeight;
  lastScroll=sc.scrollTop;
}
function channelControl(excluded){
  if(!chat?.channel)return;
  const b=ui("toggle");
  b.hidden=!chat.active&&!excluded||chat.analyzable===false;
  b.textContent=excluded?"Вернуть в разбор":"Исключить из разбора";
  b.onclick=async()=>{
    try{
      const current=chat;
      await writeFeed("/api/"+(excluded?"resume":"exclude")+"?source="+current.id,{});
      current.active=excluded;
      if(chat===current)channelControl(!excluded);
      if(!news)await refresh();
    }catch(e){error(e)}
  };
  for(const f of posts.querySelectorAll(".votes"))f.hidden=excluded||chat.analyzable===false;
}
let activePage;
function page(dir,target){
  if(loading||!chat||(!firstReady&&dir!=="first")||jumping&&dir!=="tail")return Promise.resolve();
  loading=true;
  return activePage=loadPage(dir,target);
}
async function loadPage(dir,target){
  const id=epoch,c=chat,latestAtRequest=c.lastMid;
  const old=posts.querySelectorAll("article[data-mid]");
  const anchor=(dir==="before"?old[0]?.dataset.first:old[old.length-1]?.dataset.mid)||0;
  try{
    const tid=topic?.id||0;
    let data;
    if(dir==="first"){
      const url="/api/open/"+c.id+"?topic="+tid+"&first=true";
      if(closingChat)await closingChat;
      if(id!==epoch)return;
      try{data=await api(url,{})}
      catch(err){
        if(id!==epoch)return;
        if(err.status!==504)throw err;
        empty("Telegram отвечает дольше обычного. Повторяем запрос…");
        data=await api(url,{});
      }
    }else if(dir==="tail")data=await api("/api/history/"+c.id+"?direction=first&anchor="+target+"&tail=true");
    else data=await api("/api/history/"+c.id+"?direction="+dir+"&anchor="+anchor+"&topic="+tid);
    if(id!==epoch)return;
    if(dir==="tail"){
      if(!data.messages.every(m=>m.source===c.id)||data.messages.at(-1)?.mid!==target)throw Error();
      clearPhotos(posts);
      for(const el of posts.querySelectorAll("video,audio"))unload(el);
      posts.replaceChildren();
      topEnd=end=afterStalled=false;
      revision=data.revision||revision;
    }
    // Preserve the reader's actual position if they scrolled a provisional page.
    let keep;
    if(posts.inert&&posts.previewStart!==sc.scrollTop){
      const edge=sc.getBoundingClientRect().top;
      const visible=[...posts.children].find(el=>el.dataset.mid&&el.getBoundingClientRect().bottom>edge);
      if(visible)keep={mid:visible.dataset.mid,top:visible.getBoundingClientRect().top};
    }
    if(dir==="first"&&posts.inert){clearPhotos(posts);posts.replaceChildren();posts.inert=false}
    if(dir==="first")revision=data.revision||0;
    if(dir==="first"||data.messages.length)posts.querySelectorAll(":scope > .empty").forEach(n=>n.remove());
    if(dir==="first")readThrough=Math.max(readThrough,Number(data.boundary||0));
    if(data.gap&&!readThrough){
      gap=true;ui("desc").textContent="Есть более ранние непрочитанные";
      const read=button("Читать с этого места",b=>{
        if(confirm("Отметить более ранние сообщения прочитанными в Telegram?")){
          gap=false;b.remove();schedule();
        }
      });
      read.id="readHere";ui("bar").append(read);
    }
    const before=sc.scrollHeight;
    const nodes=[];
    for(const m of data.messages){
      const album=m.album&&m.album!=="0";
      const existing=album?[...posts.querySelectorAll("article[data-album]")].find(el=>el.dataset.album===m.album&&el.dataset.source===m.source):null;
      if(existing){
        const parts=new Map();
        for(const x of [...(existing.message.parts||[existing.message]),...(m.parts||[m])])parts.set(x.mid,x);
        if(parts.size>(existing.message.parts?.length||1)){
          const seq=[...parts.values()].sort((a,b)=>Number(a.mid)-Number(b.mid));
          const updated={...m,parts:seq,mid:seq.at(-1).mid,first:seq[0].mid,label:m.label||existing.message.label};
          clearPhotos(existing);existing.replaceWith(article(updated));
        }
      }else if(!posts.querySelector('[data-mid="'+m.mid+'"]'))nodes.push(article(m));
    }
    if(dir==="first")unreadBoundary=(topic?.unread??c.unread)?Number(data.boundary):0;
    const insert=where=>{
      posts[where](...nodes);
      if(data.messages.length&&!c.channel)groupMessages();
    };
    if(dir==="before"){
      const top=sc.scrollTop;
      insert("prepend");sc.scrollTop=top+sc.scrollHeight-before;lastScroll=sc.scrollTop;topEnd=!nodes.length;
    }
    else{
      insert("append");
      if(dir==="first"){
        positionFirst(data,c);
        if(keep){
          const target=nodes.find(node=>node.dataset.mid===keep.mid);
          if(target)sc.scrollTop+=target.getBoundingClientRect().top-keep.top;
        }
        if(!nodes.length)empty("Нет сообщений.");
      }
      if(dir==="after"){
        end=!data.messages.length&&(!c.channel||Number(c.lastMid||0)<=Number(anchor));
        // An empty or duplicate page can arrive before TDLib has caught up.
        // Wait for a new update or the periodic refresh instead of spinning.
        const last=posts.querySelectorAll("article[data-mid]");
        afterStalled=!end&&latestAtRequest===c.lastMid&&last[last.length-1]?.dataset.mid===anchor;
        if(end&&c.channel)showSponsors(c.id,id).catch(()=>{});
      }
    }
    channelControl(data.excluded);
    if(dir==="first"){
      firstReady=true;
      setKeyboard(data.replyMarkup);
      prepareComposer(id,c,tid);
    }
    if(nodes.length||dir!=="first")schedule();
    if(dir==="first"&&nodes.length)preload();
  }catch(e){
    if(id!==epoch)return;
    if(dir==="after")afterStalled=true;
    if(dir==="first"){clearPhotos(posts);posts.inert=false;empty("История недоступна.");posts.append(button("Повторить",()=>openChat(c,topic,true)))}
    throw e;
  }finally{
    if(epoch===id){
      loading=false;
      syncNextChannel();
    }
  }
}
const dayLabel=new Intl.DateTimeFormat("ru",{day:"numeric",month:"long",year:"numeric"});
let unreadBoundary=0,readThrough=0;
const regularMessage=/^message(Text|AnimatedEmoji|Photo|Video|VideoNote|VoiceNote|Audio|Document|Animation|Sticker|Contact|Location|Venue|Poll|Dice|Game|Story|PaidMedia|Checklist)$/;
function continuesSeries(a,b){
  if(!a||a.source!==b.source||!!a.out!==!!b.out||a.topic!==b.topic||
     a.signature!==b.signature||Math.abs(b.published-a.published)>=15*60||
     !regularMessage.test(a.kind)||!regularMessage.test(b.kind))return false;
  // Only a private chat can identify a missing sender by direction alone.
  const from=a.author?.id,to=b.author?.id;
  if(from&&to?from!==to:!chat.private)return false;
  if(chat.saved&&(a.forwarded||b.forwarded)){
    return !!a.forwarded?.id&&a.forwarded.id===b.forwarded?.id;
  }
  return true;
}
function groupMessages(){
  if(news||!chat||chat.channel)return;
  const groups=[],used=new Set();
  let group,previous;
  for(const el of posts.querySelectorAll("article.bubble")){
    const m=el.message;
    const date=el.dayLabel??=dayLabel.format(m.published*1000);
    const newDay=date!==group?.date;
    const unread=unreadBoundary&&Number(previous?.mid)<=unreadBoundary&&Number(m.mid)>unreadBoundary;
    if(newDay||unread||!continuesSeries(previous,m)){
      const divider=newDay?date:unread?"Непрочитанные сообщения":null;
      group={date,divider,items:[]};groups.push(group);
    }
    group.items.push(el);
    const parent=el.parentElement;
    if(!group.run&&parent!==posts&&!used.has(parent)){
      group.run=parent;used.add(parent);
    }
    previous=m;
  }
  // Reuse mounted series across history pages. Moving a playing video can reset it.
  let next=null;
  for(const {divider,items,run=create("div",null,"series")} of groups.reverse()){
    if(!run.parentElement)posts.insertBefore(run,next);
    const author=items.findLast(el=>el.message.author?.id)?.sender||items.at(-1).sender;
    let avatar=run.querySelector(":scope > .avatar");
    if(!avatar||run.sender!==author){
      if(avatar){clearPhotos(avatar);avatar.remove()}
      run.sender=author;avatar=portrait(author);run.append(avatar);
    }
    let ref=avatar;
    for(const el of items.reverse()){
      if(el.parentElement!==run){
        if(run.moveBefore)run.moveBefore(el,ref);else run.insertBefore(el,ref);
      }
      ref=el;
    }
    next=run;
    if(divider){
      const old=run.previousElementSibling;
      if(old?.classList.contains("day")&&old.textContent===divider)next=old;
      else{next=create("div",divider,"day");run.before(next)}
      used.add(next);
    }
    used.add(run);
  }
  for(const node of posts.querySelectorAll(":scope > .series,:scope > .day")){
    if(!used.has(node)){clearPhotos(node);node.remove()}
  }
  if(selection)syncSelection();
}
async function showSponsors(cid,id){
  if(posts.querySelector(".sponsor"))return;
  const d=await api("/api/sponsors/"+cid);
  if(id!==epoch)return;
  const a=d.ads[0];if(!a)return;
  const box=create("article",null,"sponsor");box.dataset.sponsor=a.mid;
  box.append(create("p",a.recommended?"Рекомендация":"Реклама","empty"),create("p",a.title),create("p",a.text));
  if(a.info||a.sponsor)box.append(create("p",[a.info,a.sponsor].filter(Boolean).join(" · ")));
  box.append(button(a.button,async()=>{
    const url=new URL(a.url);
    if(["http:","https:"].includes(url.protocol)&&confirm("Открыть "+url.hostname+"?")){
      window.open(url.href,"_blank","noopener,noreferrer");await api("/api/sponsor/"+cid+"/"+a.mid,{});
    }
  }));
  posts.append(box);schedule();
}
function stopVideo(el){
  el.muted=true;el.manual=false;
  if(!el.paused){el.stoppedByHub=true;el.pause()}
}
function pauseVideos(){
  for(const el of posts.querySelectorAll("video"))stopVideo(el);
}
function playVisible(el){
  if(el.paused&&!el.held&&!el.ended&&el.hasAttribute("src")){
    el.muted=true;el.autoStart=true;
    el.play().catch(e=>{
      el.autoStart=false;
      if(e.name!=="AbortError"&&el.isConnected&&el.paused)el.held=true;
    });
  }
}
function configureVideo(el,item,preview){
  const animation=item.kind==="messageAnimation",note=item.kind==="messageVideoNote";
  el.controls=!(animation||note);el.defaultMuted=true;el.muted=true;el.playsInline=true;
  el.loop=animation||note;
  el.preload=preview?"metadata":"none";
  el.onpause=()=>{
    if(!el.stoppedByHub&&el.hasAttribute("src"))el.held=true;
    el.stoppedByHub=false;
  };
  el.onplay=()=>{
    el.held=false;el.manual=!el.autoStart;el.autoStart=false;
    if(el.controls&&!preview)for(const other of posts.querySelectorAll("video[controls]"))if(other!==el)stopVideo(other);
  };
  if(animation||note){
    el.tabIndex=0;el.setAttribute("role","button");
    el.setAttribute("aria-label",note?"Кружок · пауза или воспроизведение":"GIF · пауза или воспроизведение");
    el.onclick=()=>{if(el.paused)el.play().catch(()=>{});else el.pause()};
    el.onkeydown=e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();el.click()}};
  }
}
function soundControl(player,toggle){
  const sound=button("",toggle,"noteSound");
  const draw=()=>{
    sound.setAttribute("aria-label",player.muted?"Включить звук":"Выключить звук");
    sound.title=sound.getAttribute("aria-label");
    sound.innerHTML=player.muted?'<svg viewBox="0 0 24 24"><path d="M3 9h4l5-4v14l-5-4H3zM16 10l5 5m0-5-5 5"/></svg>':'<svg viewBox="0 0 24 24"><path d="M3 9h4l5-4v14l-5-4H3zM16 9q3 3 0 6m3-9q6 6 0 12"/></svg>';
  };
  player.onvolumechange=draw;draw();
  return sound;
}
function mediaTime(seconds){
  const n=Math.ceil(Math.max(0,seconds||0));
  return [Math.floor(n/60),n%60].map(x=>String(x).padStart(2,"0")).join(":");
}
function noteControls(slot,player,item,preview){
  const listen=()=>{
    if(!preview)return startListening(item);
    player.muted=!player.muted;
    player.loop=player.muted;
    if(!player.muted){stopSound(player);player.currentTime=0;player.play().catch(()=>{})}
  };
  const sound=soundControl(player,listen);
  if(!preview){
    player.onclick=listen;
    player.setAttribute("aria-label","Воспроизвести кружок со звуком");
  }
  const duration=create("span","","noteDuration");
  const tick=()=>{
    duration.textContent=mediaTime((item.media.duration||player.duration||0)-(player.muted?0:player.currentTime));
  };
  player.ontimeupdate=tick;tick();
  slot.append(sound,duration);
}
// A listening session owns its player outside #posts. History replacement and
// chat changes may remove the preview, but never move or reload this player.
let listening=null;
function stopListening(){
  if(!listening)return;
  const current=listening;
  listening=null;
  unload(current.player);
  current.slot?.classList.remove("listening");
  current.box.remove();
  schedule();
}
function stopSound(except){
  stopListening();
  for(const el of document.querySelectorAll("video,audio")){
    if(el!==except&&!el.muted)el.pause();
  }
}
function placeListening(){
  if(!listening)return;
  const {box,item}=listening;
  const slot=listening.slot?.isConnected?listening.slot:[...posts.querySelectorAll(".tile")].find(({playable:p})=>
    p&&p.source===item.source&&p.mid===item.mid&&p.playback===item.playback);
  if(slot!==listening.slot){
    listening.slot?.classList.remove("listening");
    listening.slot=slot;
    slot?.classList.add("listening");
    const preview=slot?.querySelector("video,audio");
    if(preview)unload(preview);
  }
  const rect=slot?.getBoundingClientRect(),area=sc.getBoundingClientRect();
  const inline=box.classList.contains("round")&&rect?.width&&
    rect.top>=area.top&&rect.bottom<=area.bottom&&rect.left>=area.left&&rect.right<=area.right;
  box.classList.toggle("inline",!!inline);
  const history=historyPanel.getBoundingClientRect();
  const top=history.height?history.top:$("header").getBoundingClientRect().bottom;
  box.style.setProperty("--float-top",top+12+"px");
  box.style.setProperty("--float-max",Math.max(106,(history.height||innerHeight-top)*.6)+"px");
  if(inline){
    box.style.setProperty("--left",rect.left+"px");
    box.style.setProperty("--top",rect.top+"px");
    box.style.setProperty("--diameter",rect.width+"px");
  }
}
new ResizeObserver(placeListening).observe(historyPanel);
function pinchListening(box){
  const points=new Map();
  let initialDistance,initialWidth;
  function distance(){
    const [a,b]=points.values();
    return Math.hypot(a.clientX-b.clientX,a.clientY-b.clientY);
  }
  box.onpointerdown=e=>{
    if(e.pointerType!=="touch"||box.classList.contains("inline")||!box.classList.contains("round"))return;
    box.setPointerCapture(e.pointerId);
    points.set(e.pointerId,e);
    if(points.size===2){
      initialDistance=distance();
      initialWidth=box.offsetWidth;
    }
  };
  box.onpointermove=e=>{
    if(!points.has(e.pointerId))return;
    points.set(e.pointerId,e);
    if(points.size===2&&initialDistance){
      box.style.setProperty("--size",initialWidth*distance()/initialDistance+"px");
    }
  };
  box.onlostpointercapture=e=>points.delete(e.pointerId);
}
function startListening(item,position=0){
  if(document.hidden||document.documentElement.classList.contains("locked"))return;
  stopSound();
  const box=create("div");
  box.id="listening";
  box.setAttribute("role","group");
  box.setAttribute("aria-label","Воспроизведение сообщений");
  pinchListening(box);
  document.body.append(box);
  playMessage(box,item,position);
}
function playMessage(box,item,position=0){
  const round=item.kind==="messageVideoNote";
  const player=create(round?"video":"audio");
  player.playsInline=true;
  player.muted=false;
  const close=button("×",stopListening,"stopListening");
  close.setAttribute("aria-label","Закрыть плеер");
  const play=playButton(player);
  const duration=create("span","","noteDuration");
  player.ontimeupdate=()=>duration.textContent=mediaTime((player.duration||item.media.duration)-player.currentTime);
  player.ontimeupdate();
  if(listening){
    unload(listening.player);
    listening.slot?.classList.remove("listening");
  }
  const current=listening={box,item,player};
  box.classList.toggle("round",round);
  box.replaceChildren(player,play,duration,close);
  if(round)box.append(soundControl(player,()=>player.muted=!player.muted));
  else{
    player.controls=true;
    play.hidden=duration.hidden=true;
  }
  placeListening();
  const path="/"+item.source+"/"+item.mid;
  const query="?topic="+(item.topic||0)+"&playback="+encodeURIComponent(item.playback);
  player.src=item.playback?portal.media("/media"+path+query):attachmentUrl(item);
  if(position)player.currentTime=position;
  player.onerror=()=>{
    if(current!==listening)return;
    stopListening();toast("Сообщение недоступно");
  };
  player.onended=async()=>{
    if(current!==listening)return;
    if(!item.playback)return stopListening();
    try{
      const next=(await api("/api/playback"+path+query)).next;
      if(current!==listening||!player.ended)return;
      if(!next||next.source!==item.source||Number(next.topic||0)!==Number(item.topic||0)||
         !next.playback||!["messageVideoNote","messageVoiceNote"].includes(next.kind)||
         Number(next.mid)<=Number(item.mid))return stopListening();
      playMessage(box,next);
    }catch(e){
      if(current===listening){stopListening();error(e)}
    }
  };
  player.play().catch(()=>{
    if(current===listening&&player.paused)play.focus({preventScroll:true});
  });
}
function stopLockedMedia(){
  stopListening();
  for(const el of document.querySelectorAll("audio,video"))el.pause();
}
new MutationObserver(()=>{
  if(document.documentElement.classList.contains("locked"))stopLockedMedia();
}).observe(document.documentElement,{attributeFilter:["class"]});
window.addEventListener("pagehide",stopLockedMedia);
function mountVideoPreview(slot,player,item,post){
  player.controls=false;
  player.classList.add("clipPreview");
  player.tabIndex=0;player.setAttribute("role","button");
  const expand=()=>lightbox(item,post);
  player.onclick=expand;
  player.onkeydown=e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();expand()}};
  if(item.media.poster){
    const poster=create("img","","videoPoster");
    poster.alt="";poster.dataset.url=attachmentUrl(item,true);
    player.hasPoster=true;
    player.onloadeddata=()=>poster.hidden=true;
    player.onemptied=()=>poster.hidden=false;
    poster.onerror=()=>{
      if(!poster.hasAttribute("src")||!poster.isConnected)return;
      player.hasPoster=false;poster.remove();preload();
    };
    slot.append(poster);
  }
  const open=button("⛶",expand,"expand");
  open.setAttribute("aria-label","Открыть видео в галерее");
  player.setAttribute("aria-label",open.getAttribute("aria-label"));
  slot.append(open);
}
function albumLayout(grid,items){
  // Partition in sending order. Minimize uneven heights without cropping portrait shots.
  const ratios=items.map(({media:m})=>m.width&&m.height?m.width/m.height:1);
  const n=items.length,cost=Array(n+1).fill(Infinity),next=[];
  cost[n]=0;
  for(let i=n-1;i>=0;i--){
    let sum=0;
    for(let j=i;j<Math.min(i+4,n);j++){
      sum+=ratios[j];
      const height=1/sum;
      const score=cost[j+1]+(height-.60)**2+.02+(j===i&&sum<1.35 ? .35 : 0);
      if(score<cost[i]-1e-8){cost[i]=score;next[i]=j+1}
    }
  }
  const tiles=[...grid.children];
  for(let i=0;i<n;i=next[i]){
    const row=create("div",null,"albumRow"),slice=ratios.slice(i,next[i]);
    row.style.aspectRatio=String(Math.max(.75,slice.reduce((a,b)=>a+b,0)));
    row.style.gridTemplateColumns=slice.map(r=>"minmax(0,"+r+"fr)").join(" ");
    row.append(...tiles.slice(i,next[i]));grid.append(row);
  }
}
function mountMedia(host,m,preview=false){
  const items=(m.parts||[m]).filter(x=>x.media);
  if(!items.length)return;
  const grid=create("div",null,"attachments");
  if(items.length>1&&items.every(x=>!x.media.mime.startsWith("audio"))){
    grid.classList.add("album");
  }
  host.append(grid);
  for(const item of items){
    const slot=create("div",null,"tile");grid.append(slot);
    const animation=item.kind==="messageAnimation",note=item.kind==="messageVideoNote";
    if(note)slot.classList.add("note");
    if(animation)slot.classList.add("gif");
    function add(){
      const tag=item.media.mime.startsWith("image")?"img":item.media.mime.startsWith("video")?"video":"audio";
      const player=create(tag);
      const url=attachmentUrl(item);
      if(!canExport(m)||!canExport(item))player.setAttribute("controlsList","nodownload");
      if(tag==="video")configureVideo(player,item,preview);
      else if(tag==="audio"){
        player.controls=true;player.preload=preview?"metadata":"none";
        if(!preview&&item.kind==="messageVoiceNote"){
          player.onplay=()=>{
            if(player.isConnected&&!player.paused)startListening(item,player.currentTime);
          };
        }
      }
      else{
        player.alt=animation?"GIF":"Фотография";
        if(!preview){
          player.tabIndex=0;player.setAttribute("role","button");
          const expand=()=>lightbox(item,m);
          player.onclick=expand;
          player.onkeydown=e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();expand()}};
        }
      }
      if(!note&&item.media.width&&item.media.height&&!grid.classList.contains("album")){
        player.width=item.media.width;player.height=item.media.height;
        player.style.aspectRatio=item.media.width+"/"+item.media.height;player.style.height="auto";
      }
      player.onerror=()=>{
        if(!player.hasAttribute("src")||!player.isConnected)return;
        if(player.hasPoster){
          const poster=slot.querySelector(".videoPoster");
          poster.hidden=false;
          player.held=true;
          return;
        }
        delete slot.playable;
        slot.replaceChildren(button("Загрузить ещё раз",()=>{add();if(!preview)preload()}));
      };
      slot.replaceChildren(player);
      if(note)noteControls(slot,player,item,preview);
      if(!preview&&(note||item.kind==="messageVoiceNote"))slot.playable=item;
      if(tag==="video"&&!preview&&!animation&&!note)mountVideoPreview(slot,player,item,m);
      if(preview){player.src=url;if(animation&&tag==="video")playVisible(player)}
      else player.dataset.url=url;
    }
    if(item.media.spoiler)slot.append(button("Показать вложение",()=>{add();if(!preview)preload()}));else add();
  }
  if(grid.classList.contains("album"))albumLayout(grid,items);
}
async function openOriginal(chat,mid){
  const tab=window.open("about:blank","_blank");
  if(tab)tab.opener=null;
  try{
    const link=await api("/api/original/"+chat+"/"+mid);
    if(tab)tab.location.replace(link.url);
    else toast("Браузер заблокировал открытие ссылки");
  }catch{tab?.close();toast("Оригинал недоступен")}
}
const subscription=button("Подписка",()=>offerSubscription(),"subscription");
subscription.hidden=true;
subscription.setAttribute("aria-haspopup","dialog");
ui("bar").append(subscription);
const originStates={
  conflict:"Оригинал уже оценён иначе. Твоя оценка сохранена.",
  pending:"Заявка отправлена. После одобрения Hub продолжит подключение.",
  guard:"Подтверди вступление у бота канала в Telegram.",
  declined:"Telegram отклонил заявку.",
  checking:"Проверяем статус подписки в Telegram.",
  linked:"Оригинал отмечен как интересный · канал в разборе",
  linkedMissing:"Канал в разборе. Описание фото недоступно. Hub учтёт текст, если он есть.",
  subscribed:"Канал в чатах Telegram",
  managed:"Ты управляешь этим каналом.",
  left:"Подписка отменена · канал исключён из разбора"
};
async function offerSubscription(m){
  const view=epoch;
  const run=dialog(m?"Первоисточник":"Подписка");
  const current=()=>run===dialogRun&&picker.open&&view===epoch;
  const input=m?{ref:m.forwarded.ref}:{source:chat.id};
  const path=m?"/api/origin/preview":"/api/subscription/preview";
  pickerBody.append(create("p","Проверяем подписку…","actionSummary"));
  try{
    const data=await api(path,input);
    if(!current())return;
    if(!data.ticket){
      ui("dialogTitle").textContent=data.name;
      pickerBody.replaceChildren(create("p",originStates[data.state],"actionSummary"));
      return;
    }
    const leave=data.action==="leave";
    const confirmLabel=leave?"Отписаться":m?
      (data.subscribed?"Добавить в разбор":"Подписаться и добавить в разбор"):
      data.action==="show"?"Показать в чатах":"Подписаться";
    const details=leave?
      "Канал исчезнет из чатов Telegram и разбора. "+(data.private?
        "Ты потеряешь доступ. Для возврата может понадобиться новое приглашение.":""):
      m?"Канал появится в чатах Telegram и в «На разбор». Оригинал получит лайк. Hub разберёт текст и фото.":
      "Канал появится в обычных чатах Telegram.";
    const accept=button(confirmLabel,async b=>{
      b.disabled=true;
      try{
        const result=await writeFeed("/api/subscription/confirm",{ref:data.ticket});
        if(result.state==="left"&&view===epoch){
          picker.close();
          await switchView(false);
          toast(originStates.left);
          return;
        }
        if(!news&&view===epoch)refresh().catch(error);
        if(!current())return;
        if(["linked","subscribed"].includes(result.state)){
          picker.close();toast(originStates[result.state]);
        }else pickerBody.replaceChildren(create("p",originStates[result.state],"actionSummary"));
      }catch(e){
        if(current()){
          warn(e);
          pickerBody.replaceChildren(button("Проверить статус",()=>offerSubscription(m),"primary"));
        }
      }
    },leave?"dangerOption":"primary");
    pickerBody.replaceChildren(create("strong",data.name,"actionSummary subscriptionName"),
      create("p",details,"actionSummary"),accept,
      button("Отмена",()=>picker.close(),"cancelOption"));
  }catch(e){
    if(current()){pickerBody.replaceChildren();warn(e)}
  }
}
async function showOrigin(origin){
  const view=epoch,run=dialog(origin.name);
  const current=()=>run===dialogRun&&picker.open&&view===epoch;
  pickerBody.append(create("p","Загружаем оригинал…","actionSummary"));
  try{
    const data=await api("/api/origin/open",{ref:origin.ref});
    if(!current())return;
    ui("dialogTitle").textContent=data.name;
    const card=create("article",null,"originPost"),m=data.message;
    for(const p of m.parts||[m])p.originMedia=data.media;
    mountMedia(card,m,true);
    if(m.blocks)card.append(create("p",m.body));
    else captions(card,m);
    if(data.label==="like")card.append(create("small","Интересно","actionSummary"));
    if(data.photoMissing)card.append(create("small","Описание фото недоступно","actionSummary"));
    const history=button("Открыть канал",()=>{
      picker.close();
      if(news)switchView(false).then(()=>openChat({id:data.source,name:data.name,channel:true,active:data.active})).catch(error);
      else openChat({id:data.source,name:data.name,channel:true,active:data.active}).catch(error);
    },"primary");
    pickerBody.replaceChildren(card,history);
  }catch(e){
    if(current())pickerBody.replaceChildren(create("p","Оригинал недоступен","actionSummary"));
  }
}
function forwardLabel(el,origin){
  if(!origin)return;
  const box=create("div",null,"origin");
  const prefix=create("small",origin.person?"Переслано от":"Переслано из");
  const label=origin.name+(origin.signature?" · "+origin.signature:"");
  let line=create("b");
  if(origin.ref){
    line=button("",()=>showOrigin(origin));
    line.title="Открыть оригинал в Hub";
    line.append(prefix);
  }else box.append(prefix);
  if(origin.avatar)line.append(portrait(origin));
  line.append(label);box.append(line);el.append(box);
}
function attachmentUrl(item,poster=false){
  const params=new URLSearchParams();
  if(item.block!=null)params.set("block",item.block);
  if(poster)params.set("poster","true");
  if(item.originMedia){
    params.set("origin",item.originMedia);
    return portal.media("/media/"+item.source+"/"+item.mid+"?"+params);
  }
  return portal.media("/media/"+item.source+"/"+item.mid+(params.size?"?"+params:""),topic?.id||0);
}
function richTable(block){
  const scroll=create("div",null,"richTable"),table=create("table");
  scroll.tabIndex=0;scroll.setAttribute("role","region");
  scroll.setAttribute("aria-label",block.caption?.body||"Таблица");
  if(block.caption?.body)table.append(formatted(block.caption,"caption"));
  const body=create("tbody");
  for(const line of block.cells){
    const tr=create("tr");
    for(const cell of line){
      const td=formatted(cell,cell.header?"th":"td");
      td.colSpan=cell.cols||1;td.rowSpan=cell.rows||1;
      if(["left","right","center"].includes(cell.align))td.className="cell-"+cell.align;
      tr.append(td);
    }
    body.append(tr);
  }
  table.append(body);scroll.append(table);return scroll;
}
function drawRichBlocks(box,m){
  const stack=[box];
  for(const [index,block] of m.blocks.entries()){
    const parent=stack.at(-1);
    if(block.kind==="end"){if(stack.length>1)stack.pop();continue}
    if(["list","item","quote","details"].includes(block.kind)){
      const tag={list:block.ordered?"ol":"ul",item:"li",quote:"blockquote",details:"details"}[block.kind];
      const group=create(tag);
      if(tag==="li"){
        if(block.value)group.value=block.value;
        if(["a","A","i","I","1"].includes(block.numbering))group.type=block.numbering;
        if(block.label&&block.label!=="•"){
          group.className="labeled";group.append(create("span",block.label,"marker"));
        }
      }
      if(tag==="details"){
        group.open=!!block.open;
        group.append(block.body?formatted(block,"summary"):create("summary","Цитата"));
        group.ontoggle=()=>{schedule();preload()};
      }
      parent.append(group);stack.push(group);continue;
    }
    if(block.kind==="table"){parent.append(richTable(block));continue}
    if(block.media)mountMedia(parent,richMedia(m,block,index));
    if(block.kind==="divider"){parent.append(create("hr"));continue}
    if(!block.body)continue;
    if(block.kind==="button"&&block.url){
      try{
        const url=new URL(block.url);
        if(["https:","http:"].includes(url.protocol)){
          const a=create("a",block.body+" ↗","richButton");
          a.href=url.href;a.target="_blank";a.rel="noopener noreferrer";
          a.onclick=e=>{if(!confirm("Перейти на "+url.hostname+"?"))e.preventDefault()};
          parent.append(a);continue;
        }
      }catch{}
    }
    const heading=block.kind==="heading";
    const tag=heading?"h"+Math.min(6,Math.max(1,block.level||3)):
      block.kind==="code"?"pre":block.kind==="pull"?"blockquote":"p";
    const node=formatted(block,tag);
    if(heading)node.className="richHeading";
    if(block.kind==="credit"||block.kind==="mediaCaption")node.className="richCredit";
    parent.append(node);
  }
}
function richMedia(m,block,index){
  return {source:m.source,mid:m.mid,published:m.published,kind:block.mediaKind,media:block.media,
    block:index,author:m.author,name:m.name,richParent:m};
}
function richContent(host,m){
  const box=create("div",null,"richPost");host.append(box);
  box.dir=m.rtl?"rtl":"auto";
  drawRichBlocks(box,m);
  if(m.partial&&!posts.inert){
    const retry=button("Показать полностью",async b=>{
      b.disabled=true;
      try{
        const full=await api("/api/rich/"+m.source+"/"+m.mid+"?topic="+(topic?.id||0));
        if(!box.isConnected)return;
        if(!full.blocks?.length||full.partial)throw Error();
        Object.assign(m,{body:full.body,blocks:full.blocks,partial:false});
        box.replaceChildren();drawRichBlocks(box,m);schedule();
      }catch{b.disabled=false;b.textContent="Повторить загрузку"}
    });
    retry.className="loadRich";box.append(retry);
    richLoader.observe(retry);
  }else if(!box.childElementCount&&!m.partial){
    box.append(button("Открыть публикацию в Telegram",()=>openOriginal(m.source,m.mid)));
  }
}
const richLoader=new IntersectionObserver(entries=>{
  for(const {target,isIntersecting} of entries){
    if(!isIntersecting||!target.isConnected)continue;
    richLoader.unobserve(target);target.click();
  }
},{root:sc,rootMargin:"500px"});
function captions(host,m){
  if(m.blocks){richContent(host,m);return}
  const done=new Set();
  for(const p of m.parts||[m]){
    if(!p.body||done.has(p.body))continue;
    host.append(formatted(p));done.add(p.body);
  }
  if(!done.size&&!(m.parts||[m]).some(x=>x.media)){
    const kind={messageCall:"Звонок",messageContact:"Контакт",messageLocation:"Геопозиция",messageForumTopicCreated:"Тема создана",messagePinMessage:"Закреплённое сообщение",messageChatAddMembers:"Новые участники",messageChatDeleteMember:"Участник покинул чат",messageAnimatedEmoji:"Эмодзи"};
    host.append(create("p",kind[m.kind]||"Вложение доступно в Telegram","empty"));
  }
}
function linkPreview(host,m){
  const card=m.link;
  if(!card)return;
  let url;
  try{url=new URL(card.url)}catch{return}
  if(!["http:","https:"].includes(url.protocol))return;
  const box=create("div",null,"linkCard"),anchor=create("a");
  anchor.href=url.href;anchor.target="_blank";anchor.rel="noreferrer noopener";
  if(card.confirm)anchor.onclick=e=>{if(!confirm("Открыть ссылку на "+url.hostname+"?"))e.preventDefault()};
  box.append(anchor);host.append(box);
  anchor.append(create("b",card.site||url.hostname));
  if(card.title)anchor.append(create("strong",card.title));
  if(card.description)anchor.append(create("span",card.description));
  if(!card.media)return;
  const video=card.media.mime.startsWith("video"),player=create(video?"video":"img");
  if(card.media.width&&card.media.height)player.style.aspectRatio=card.media.width+"/"+card.media.height;
  if(video){
    configureVideo(player,{kind:"messageVideo"},false);
    if(card.mediaFirst)box.prepend(player);else box.append(player);
  }else{
    player.alt=card.title||"Превью ссылки";
    if(card.small){player.className="compact";anchor.prepend(player)}
    else if(card.mediaFirst)anchor.prepend(player);
    else anchor.append(player);
  }
  player.onerror=()=>{if(player.hasAttribute("src"))player.remove()};
  player.dataset.url=portal.media("/media/"+m.source+"/"+m.mid+"?preview=true&v="+card.media.key,topic?.id);
}
function fillQuote(node,q){
  node.replaceChildren(create("b",q.author||"Ответ на сообщение"),
    create("span",q.text||(q.pending?"Загрузка…":"Сообщение недоступно")));
}
let resolving=0;
const replyQueue=new Set();
function resolveReplies(){
  while(resolving<3&&replyQueue.size){
    const node=replyQueue.values().next().value;
    replyQueue.delete(node);
    if(!node.isConnected)continue;
    resolving++;
    api(node.lookup).then(q=>{
      if(node.isConnected&&q){node.quote=q;fillQuote(node,q)}
    }).catch(()=>{
      fillQuote(node,{...node.quote,pending:false,text:node.quote.text||"Повторить загрузку"});
    }).finally(()=>{resolving--;resolveReplies()});
  }
}
const replyLoader=new IntersectionObserver(entries=>{
  for(const {target,isIntersecting} of entries){
    if(isIntersecting){replyLoader.unobserve(target);replyQueue.add(target)}
  }
  resolveReplies();
},{root:sc,rootMargin:"300px"});
function mountQuote(host,m){
  const node=button("",()=>{
    const q=node.quote;
    const target=[...posts.querySelectorAll("article[data-mid]")].find(el=>
      !el.closest("[hidden]")&&el.dataset.source===String(q.source)&&
      (el.dataset.mid===String(q.mid)||el.message?.parts?.some(p=>String(p.mid)===String(q.mid))));
    if(target){
      sweep=null;target.scrollIntoView({block:"center"});target.classList.add("highlight");
      setTimeout(()=>target.classList.remove("highlight"),1400);
    }else if(q.pending){replyQueue.add(node);resolveReplies()}
    else if(news&&q.source&&q.source!=="0"&&q.mid&&q.mid!=="0")return openOriginal(q.source,q.mid);
    else if(q.text){dialog(q.author||"Ответ на сообщение");pickerBody.append(create("p",q.text))}
    else toast("Сообщение недоступно");
  },"quote");
  node.quote=m.replyTo;fillQuote(node,m.replyTo);host.append(node);
  if(m.replyTo.pending){
    node.lookup="/api/reply/"+m.source+"/"+m.replyTo.via;
    if(!posts.inert)replyLoader.observe(node);
  }
}
function canExport(m){
  return !chat?.protected&&m.exportable!==false;
}
function article(m,context=false){
  const el=create("article");el.message=m;
  if(context)el.classList.add("replyContext");
  el.dataset.mid=m.mid;el.dataset.first=m.first||m.mid;el.dataset.source=m.source;
  if(m.album&&m.album!=="0")el.dataset.album=m.album;
  const by=create("div",null,"by"),bubble=!news&&!chat?.channel;
  const blind=news&&feedMode==="review";
  if(news&&m.name){
    const source=blind?create("b",m.name):button(m.name,()=>openOriginal(m.source,m.mid),"originalLink");
    if(!blind)source.title="Открыть оригинал в Telegram";
    by.append(portrait({id:m.source,name:m.name,avatar:m.avatar}),source);
  }
  if(!news&&chat?.channel)by.append(create("b",chatName(chat)));
  if(bubble){
    el.classList.add("bubble",m.out?"outgoing":"incoming");
    const author=m.author||(m.out?{name:"Вы"}:chat?.group?{name:"Участник"}:chat);
    el.sender=author;
    const label=m.out?(author.id?.startsWith("-")?"Вы · "+author.name:"Вы"):author.name;
    by.append(create("b",label));
    el.setAttribute("aria-label",(m.out?"Исходящее":"Входящее")+" · "+label);
  }
  if(m.signature)by.append(create("small",m.signature));
  if(context)by.append(create("small","Контекст","contextLabel"));
  const date=new Date(m.published*1000);
  const stamp=create("time",date.toLocaleString("ru",bubble?{hour:"2-digit",minute:"2-digit"}:{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"}));
  stamp.title=date.toLocaleString("ru");stamp.dateTime=date.toISOString();by.append(stamp);el.append(by);
  if(blind){
    if(m.forwarded)el.append(create("p","Переслано из "+m.forwarded.name,"origin"));
    if(m.replyTo||m.reply)el.append(create("blockquote",m.replyTo?.text||m.reply));
  }else{
    forwardLabel(el,m.forwarded);
    if(m.replyTo)mountQuote(el,m);
    else if(m.reply)el.append(create("blockquote",m.reply));
  }
  if(m.link?.above)linkPreview(el,m);
  mountMedia(el,m);captions(el,m);
  if(!m.link?.above)linkPreview(el,m);
  if(context||blind)return el;
  if(m.interactive&&!news)renderInteractions(el,m);
  const footer=create("footer");el.append(footer);
  if(news){
    feedActions(footer,m);
    return el;
  }
  if(chat?.channel&&!m.out&&(m.rateable??!chat?.protected))actions(footer,m);
  if(!bubble&&canExport(m)){
    const share=button("Переслать",()=>forwardFrom(m),"forward");
    share.setAttribute("aria-label",m.parts?"Переслать альбом":"Переслать");
    const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
    svg.setAttribute("viewBox","0 0 24 24");
    const path=document.createElementNS(svg.namespaceURI,"path");
    path.setAttribute("d","M3 20Q4 8 14 8V3l8 8-8 8v-5Q7 14 3 20Z");svg.append(path);
    share.replaceChildren(svg);share.title=share.getAttribute("aria-label");footer.append(share);
  }
  if(!bubble&&m.interactive){
    const react=button("",()=>pickReaction(el,m),"react");
    react.title="Реакции Telegram";react.setAttribute("aria-label",react.title);
    react.innerHTML='<svg viewBox="0 0 24 24"><path d="M20.5 11A9 9 0 1 1 14 3.2M8 10v.5m6-.5v.5M8 14q4 5 8 0M19 2v6m-3-3h6"/></svg>';
    footer.insertBefore(react,footer.querySelector(".forward"));
  }
  if(!news&&!bubble&&m.interactive){
    const reply=button("",()=>chooseReply(m),"replyAction");
    reply.title="Ответить";reply.setAttribute("aria-label",reply.title);
    reply.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 19Q20 8 10 8V3L2 11l8 8v-5q7 0 11 5Z"/></svg>';
    by.append(reply);
  }
  if(!footer.children.length)footer.remove();
  if(!news&&m.interactive)messageControls(el,by,m,bubble);
  if(selection&&bubble)mountSelection(el);
  return el;
}

const feedReasons=[["topic","Не моя тема"],["style","Не нравится подача"],["repeat","Уже видел"],["ad","Реклама"]];
const reasonName=label=>feedReasons.find(([key])=>key===label)?.[1];
const feedKey=m=>m.source+"/"+m.mid;
function decide(card,label,hint=false,confirmed){
  const m=card.message,mode=feedMode,view=epoch;
  const body={source:m.source,mid:m.mid,label,mode,revision:m.revision,stamp:m.menuStamp,
    proof:m.proof,actionId:crypto.randomUUID(),hint};
  const key=feedKey(m)+"/"+(confirmed?"vote":label);
  retries.delete(key);
  const current=()=>epoch===view&&(!confirmed||card.voteAction===body.actionId);
  if(confirmed)card.voteAction=body.actionId;
  const send=async()=>{
    if(epoch!==view||!m.proof)return;
    try{
      const result=await writeFeed("/api/decision",body);
      if(!current())return;
      if(result.proof)m.proof=result.proof;
      if(label==="unread"){
        sentViews.add(feedKey(m));
        if(marked.delete(feedKey(m))&&!includeRead&&!copiesOf)changeCount(m.category,1);
      }else if(label==="seen"||label==="like"&&mode==="all"||mode==="selected"&&result.selectedRead){
        countRead(m);
      }
      m.selectedRead=result.selectedRead??m.selectedRead;
      card.drawStatus?.();
      if(confirmed)await confirmed(result);
      return result;
    }catch(e){
      if(!current())return;
      // The channel boundary can advance while a view is in flight.
      // The displayed revision still has independent authority for a vote.
      if(e.status===409&&(label==="seen"||label==="exposed"))return;
      if(e.status===409||e.status===403||e.status===404){
        m.proof="";
        if(e.status===403||e.status===404)card.remove();
        throw e;
      }
      if(!e.status||e.status>=500||e.status===429){
        const retry=async()=>{
          if(retries.get(key)!==retry||epoch!==view||!canRead())return;
          retries.delete(key);
          try{await send()}catch(err){error(err)}
        };
        retries.set(key,retry);
        if(label==="seen"||label==="exposed")setTimeout(retry,4000);
        else toast("Действие не подтверждено. Повторить?",retry,"Повторить");
        return;
      }
      throw e;
    }
  };
  return send();
}
const feedSizes=new ResizeObserver(entries=>{
  for(const {target} of entries){
    const row=target.closest(".feedActions");
    if(!row?.isConnected)continue;
    const buttons=[...row.querySelectorAll("button")];
    const fullWidth=buttons.reduce((width,b)=>{
      const caption=b.querySelector("span");
      return width+(caption?Math.max(44,caption.offsetWidth+39):b.offsetWidth);
    },0);
    row.classList.toggle("compact",fullWidth>row.clientWidth-16);
  }
});
function feedActions(footer,m){
  const card=footer.closest("article"),mode=feedMode;
  footer.classList.add("feedActions");
  footer.setAttribute("aria-label","Личные оценки и действия");
  const vote=async(label,undo=true)=>{
    if(!card.isConnected||card.voting||!m.proof||feedMode!==mode)return;
    if(label==="like")startReading();
    card.voting=true;
    const previous=m.label||null;
    if(label==="ad")m.pendingAd=true;
    try{
      await decide(card,label||"remove",false,async result=>{
        if(!card.isConnected)return;
        m.label=result.label===undefined?label:result.label;
        draw();
        if(label==="ad"){
          const restore=hidePromotion(card);
          toast("Реклама скрыта",()=>decide(card,previous||"remove",false,()=>{
            m.label=previous;draw();restore();
          }));
        }else if(undo)toast(previous||!label?"Оценка изменена":"Оценка сохранена",()=>vote(previous,false));
        if(label==="like"&&m.forwarded?.ref&&undo&&canRead())await offerSubscription(m);
      });
    }finally{
      card.voting=false;
      m.pendingAd=false;
      schedule();
    }
  };
  const reasons=trigger=>{
    const box=feedPanel("Почему неинтересно?",trigger);
    box.append(create("small","Личная оценка · без реакции в Telegram"));
    for(const [key,name] of feedReasons)box.append(button(name,()=>{
      picker.close();
      return vote(key);
    }));
  };
  const more=trigger=>{
    const box=feedPanel("Действия с постом",trigger);
    box.append(create("small","Только для тебя"));
    if(groupTopics())box.append(button("Изменить тему · "+topicName(m.category||"pending"),()=>chooseTopic(card)));
    if(m.ad||m.label==="ad")box.append(button("Не реклама",async()=>{
      await writeFeed("/api/pilot/not-ad",{source:m.source,mid:m.mid,revision:m.revision});
      picker.close();
      if(!card.isConnected)return;
      hidePromotion(card);
      toast("Исправлено · пост доступен во «Все»");
    }));
    if(m.proof&&m.rateable!==false){
      box.append(button("Указать причину",()=>reasons(trigger)));
      if(m.label)box.append(button("Снять оценку",()=>{picker.close();return vote(null)}));
    }
    if(mode==="selected"&&m.selectedRead)box.append(button("Отметить непрочитанным в подборке",async()=>{
      picker.close();
      if(await decide(card,"unread"))toast("Снова в подборке");
    }));
    if(m.interactive||canExport(m)){
      box.append(create("h3","В Telegram"));
      if(m.interactive)box.append(button("Реакции Telegram",()=>pickReaction(card,m)));
      if(canExport(m))box.append(button(m.parts?"Переслать альбом…":"Переслать…",()=>forwardFrom(m)));
    }
  };
  const why=trigger=>{
    const box=feedPanel(trigger.title,trigger);
    if(m.picked==null)box.append(create("p","Публикация ждёт расчёта."));
    else{
      for(const reason of (m.reasons||[]).slice(0,2))box.append(create("p",reason));
      if(m.isCopy)box.append(create("p","Копия в сюжете"));
      else if(!m.picked&&!m.ad)box.append(create("p","Ниже порога"));
      if(!trial&&m.score!=null&&pilotStatus?.threshold!=null){
        box.append(create("small","Балл "+m.score.toFixed(2)+" · порог "+pilotStatus.threshold.toFixed(2)));
        if(m.model)box.append(create("small",m.model));
      }
    }
    if(!hideHints&&mode==="all"&&m.earlier>0){
      const eligible=el=>{
        const candidate=el.message,key=feedKey(candidate);
        return el.isConnected&&!el.closest("[hidden]")&&candidate.source===m.source&&
          BigInt(candidate.mid)<BigInt(m.mid)&&candidate.picked===true&&candidate.proof&&
          !candidate.ad&&!candidate.pendingAd&&candidate.label!=="ad"&&!candidate.selectedRead&&
          !marked.has(key)&&!sentViews.has(key)&&!coveredByBoundary(candidate);
      };
      const earlier=[...posts.querySelectorAll("article:not(.replyContext)")].find(eligible);
      if(earlier)box.append(button("Ранее в канале · ещё "+m.earlier,()=>{
        picker.close();
        if(eligible(earlier))earlier.scrollIntoView({block:"center"});
        else toast("Рекомендация больше недоступна. Обнови ленту.");
      }));
    }
  };
  const up=button("",()=>vote(m.label==="like"?null:"like"),"up");
  const down=button("",()=>vote(m.label&&m.label!=="like"?null:"dislike"),"down");
  const reason=button("⌄",reasons,"chooseReason"),explain=button("?",why,"why"),menu=button("⋯",more,"more");
  reason.title=reason.ariaLabel="Выбрать причину";
  menu.title=menu.ariaLabel="Ещё";
  for(const b of [reason,explain,menu])b.setAttribute("aria-haspopup","dialog");
  for(const b of [up,down]){
    b.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 10H3v11h4zm0 0 5-8c2 0 3 2 2 5l-1 2h6q3 0 2 4l-2 6q-.6 2-3 2H7"/></svg><span></span>';
    if(b===down)b.querySelector("svg").setAttribute("transform","rotate(180)");
  }
  function draw(){
    for(const b of [up,down]){
      const active=b===up?m.label==="like":!!m.label&&m.label!=="like";
      b.classList.toggle("chosen",active);
      b.setAttribute("aria-pressed",String(active));
      b.title=b.ariaLabel=b===up?"Интересно":reasonName(m.label)||"Неинтересно";
      b.querySelector("span").textContent=b===up?"Интересно":"Неинтересно";
    }
    explain.title=explain.ariaLabel=hideHints||m.picked==null?"О подборке":m.picked?"Почему в подборке?":"Почему не в подборке?";
  }
  if(m.proof&&m.rateable!==false&&!m.out){
    footer.append(up,down,reason);
    feedSizes.observe(footer);
    for(const b of [up,down])feedSizes.observe(b.querySelector("span"));
  }
  footer.append(explain,menu);
  draw();
}
function actions(el,m){
  const foot=create("div",null,"votes");el.append(foot);
  const card=el.closest("article");
  card.applyVote=label=>{
    m.label=label;
    draw();
  };
  async function vote(label,undo=true,prev=m.label??null){
    const view=epoch,dialogAtVote=dialogRun;
    const offer=()=>{
      if(!undo||!m.forwarded?.ref||view!==epoch||dialogAtVote!==dialogRun||
          !card.isConnected||card.message!==m||card.closest("[hidden]")||!canRead()||
          !document.hasFocus())return;
      const rect=card.getBoundingClientRect(),area=sc.getBoundingClientRect();
      if(rect.bottom>area.top&&rect.top<area.bottom)return offerSubscription(m);
    };
    foot.inert=true;
    if(label==="ad")m.pendingAd=true;
    const body={source:m.source,mid:m.mid,label:label||"remove"};
    const key=m.source+"/"+m.mid;
    pendingVotes.set(key,body);
    try{
      await writeFeed("/api/decision",body);
      if(pendingVotes.get(key)!==body)return false;
    }
    catch(e){
      if(pendingVotes.get(key)!==body)return false;
      throw e;
    }
    finally{
      if(pendingVotes.get(key)===body)pendingVotes.delete(key);
      foot.inert=false;
      if(label==="ad"){m.pendingAd=false;schedule()}
    }
    card.applyVote(label);
    if(!card.isConnected)return;
    let joined=false;
    if(!news&&chat?.id===m.source&&label){
      joined=!chat.active;
      chat.active=true;channelControl(false);refresh().catch(error);
    }
    if(label==="like"&&m.forwarded?.ref&&undo){
      await offer();
    }else if(undo){
      const message=joined?"Оценка сохранена · канал в разборе":prev||!label?"Оценка изменена":"Оценка учтена";
      toast(message,()=>vote(prev,false));
    }
  }
  function draw(){
    const up=button("Интересно",()=>vote(m.label==="like"?null:"like"),m.label==="like"?"chosen":"");
    const neg=m.label&&m.label!=="like";
    const down=button(m.label==="ad"?"Реклама":"Неинтересно",async()=>{
      if(neg)return vote(null);
      const prior=m.label??null;
      if(await vote("dislike",false)===false)return;
      ui("toast").hidden=true;
      for(const [k,n] of feedReasons)foot.append(button(n,()=>vote(k,true,prior),"reason"));
    },neg?"down chosen":"down");
    for(const btn of [up,down]){
      btn.setAttribute("aria-pressed",String(btn.classList.contains("chosen")));
      const icon=document.createElementNS("http://www.w3.org/2000/svg","svg");
      icon.setAttribute("viewBox","0 0 24 24");
      const path=document.createElementNS(icon.namespaceURI,"path");
      path.setAttribute("d","M7 10H3v11h4zm0 0 5-8c2 0 3 2 2 5l-1 2h6q3 0 2 4l-2 6q-.6 2-3 2H7");
      if(btn===down)path.setAttribute("transform","rotate(180 12 12)");
      icon.append(path);btn.prepend(icon);
    }
    foot.replaceChildren(up,down);
  }
  draw();
}
function unload(el){
  if(!el.hasAttribute("src"))return;
  if(el.tagName!=="IMG"){el.pause();el.removeAttribute("src");el.load()}
  else el.removeAttribute("src");
}
function preload(){
  placeListening();
  if(!canRead()){pauseVideos();return}
  lastPreload=performance.now();
  const area=sc.getBoundingClientRect(),h=area.height;
  let videos=0,best=null,rank=Infinity;
  // Measure once per post, but start requests in order of tile visibility.
  const bounds=new Map();
  const elements=[...posts.querySelectorAll("[data-url]")].map(el=>{
    const card=el.matches(".tile:not(.gif) > img")&&el.closest("article");
    if(card&&!bounds.has(card))bounds.set(card,card.getBoundingClientRect());
    return {el,r:el.getBoundingClientRect(),post:bounds.get(card)};
  });
  const distance=r=>Math.max(0,r.top-area.bottom,area.top-r.bottom);
  const outside=r=>area.top-r.bottom>h*(scrollIntent<0?2:1)||r.top-area.bottom>h*(scrollIntent<0?1:2);
  for(const {el,r,post} of elements.sort((a,b)=>distance(a.r)-distance(b.r))){
    if(el.closest("details:not([open])")){unload(el);continue}
    if(el.closest(".listening")){unload(el);continue}
    if(post){
      // A short reversal should not redownload an album or a long illustrated post.
      if(!post.height||distance(post)>3*h){unload(el);continue}
      if(outside(post))continue;
      el.fetchPriority=distance(r)===0?"high":distance(post)===0?"auto":"low";
      if(!el.hasAttribute("src"))el.src=el.dataset.url;
      continue;
    }
    const photo=el.tagName==="IMG";
    const ahead=r.top-area.bottom,behind=area.top-r.bottom;
    const fraction=(Math.min(r.bottom,area.bottom)-Math.max(r.top,area.top))/Math.max(1,Math.min(r.height,h));
    if(el.tagName==="VIDEO"&&fraction<=0)stopVideo(el);
    if(photo&&el.closest(".gif")&&fraction<=0){unload(el);continue}
    if(outside(r)){if(photo||el.paused)unload(el);continue}
    if(!photo&&behind>0&&el.paused)continue;
    if(el.matches(".clipPreview")&&fraction>=0.55){
      const score=Math.abs(r.top+r.bottom-area.top-area.bottom);
      if(score<rank){rank=score;best=el}
    }
    if(el.hasPoster)continue;
    if(!photo&&videos++>0&&ahead>0){if(el.paused)unload(el);continue}
    if(!photo)el.preload="auto";
    else el.fetchPriority=fraction>0?"high":"low";
    if(!el.hasAttribute("src"))el.src=el.dataset.url;
    if(el.tagName!=="VIDEO")continue;
    if(!el.controls&&!el.matches(".clipPreview")&&fraction>0)playVisible(el);
    const manual=(el.manual||!el.muted)&&!el.paused&&fraction>0;
    if(el.controls&&(fraction>=0.55||manual)){
      const score=manual?-1:Math.abs(r.top+r.bottom-area.top-area.bottom);
      if(score<rank){rank=score;best=el}
    }
  }
  for(const el of posts.querySelectorAll("video[controls],.clipPreview"))if(el!==best)stopVideo(el);
  if(best){
    if(!best.hasAttribute("src"))best.src=best.dataset.url;
    playVisible(best);
  }
}
function canRead(){
  return !document.hidden&&!document.documentElement.classList.contains("locked")&&
    sc.clientWidth>0&&sc.clientHeight>0&&!picker.open&&!viewer.open&&!contextBox.open&&(news||firstReady);
}
const nextButton=ui("nextChannel"),pullPreview=ui("channelPull");
const jumpButton=ui("jumpEnd");
let jumping=false,jumpBoundary=0n;
jumpButton.onclick=()=>{if(firstReady&&chat?.channel)readDialog(chat,true)};
function syncJump(){
  const anchor=lastChannelPost()?.dataset.mid;
  jumpButton.hidden=!firstReady||!chat?.channel||news||
    (sc.scrollHeight-sc.clientHeight-sc.scrollTop<=2&&BigInt(chat.lastMid||0)<=BigInt(anchor||0));
}
const pullThreshold=90, wheelIdle=200,passedChannels=new Map();
let pull=null,lastWheel=-Infinity,pressedChannel=null;
function nextChannel(){
  return directory?.nextChannels?.find(c=>c.channel&&c.unread>0&&c.id!==chat?.id&&
    !readingAll.has(c.id)&&(!passedChannels.has(c.id)||passedChannels.get(c.id)!==c.lastMid));
}
function atChannelEnd(){
  return !news&&chat?.channel&&!topic&&!selection&&!gap&&end&&!loading&&canRead()&&
    document.hasFocus()&&sc.scrollHeight-sc.clientHeight-sc.scrollTop<=2;
}
function cancelPull(){
  clearTimeout(pull?.timer);
  pull=null;
  pullPreview.classList.remove("active","ready");
}
async function extendNextChannels(d){
  // Only a backlog of pending read receipts can exhaust the compact top eight.
  const revision=d.readRevision;
  if(d.extendedRevision===revision||d.pendingRevision===revision)return;
  d.pendingRevision=revision;
  try{
    for(let attempt=0;attempt<2;attempt++){
      if(directory!==d||d.readRevision!==revision||news)return;
      try{
        const full=await api("/api/chats?folder=unread");
        if(directory!==d||d.readRevision!==revision||full.readRevision!==revision||
           !Array.isArray(full.nextChannels))return;
        d.nextChannels=full.nextChannels;
        d.extendedRevision=revision;
        syncNextChannel();
        return;
      }catch(e){
        if(directory!==d||d.readRevision!==revision)return;
        if(e.status===401)return error(e);
        if(attempt||e.status&&e.status<500)return;
        await new Promise(resolve=>setTimeout(resolve,350));
      }
    }
  }finally{
    if(d.pendingRevision===revision)delete d.pendingRevision;
  }
}
function syncNextChannel(latest){
  if(news||!chat?.channel)return;
  if(latest?.lastMid){
    const retry=afterStalled&&latest.lastMid!==chat.lastMid;
    if(retry)afterStalled=false;
    chat.lastMid=latest.lastMid;
    const anchor=lastChannelPost()?.dataset.mid;
    if(retry||end&&BigInt(chat.lastMid)>BigInt(anchor||0)){
      end=false;
      schedule();
    }
  }
  syncJump();
  const target=end&&!gap&&nextChannel();
  if(pull&&(!atChannelEnd()||pull.target.id!==target?.id))cancelPull();
  if(pressedChannel?.id!==target?.id)pressedChannel=null;
  nextButton.hidden=!target;
  if(!target){
    if(end&&!gap&&directory?.nextChannels?.length===8)
      extendNextChannels(directory);
    return;
  }
  if(nextButton.dataset.cid!==target.id||nextButton.dataset.avatar!==String(target.avatar)){
    clearPhotos(nextButton);
    nextButton.querySelector(".avatar")?.remove();
    nextButton.prepend(portrait(target));
    nextButton.dataset.cid=target.id;
    nextButton.dataset.avatar=target.avatar;
  }
  setText(nextButton.querySelector("b"),chatName(target));
  nextButton.title="Следующий канал · "+chatName(target);
  nextButton.setAttribute("aria-label",nextButton.title);
}
function goToNextChannel(target){
  if(!atChannelEnd()||!target||target.id!==nextChannel()?.id)return;
  clearTimeout(viewTimer);
  record();
  // A read acknowledgement can arrive after the next channel has already opened.
  const current=directory.nextChannels.find(c=>c.id===chat.id);
  if(current&&lastSeen.has(chat.id+"/"+current.lastMid))passedChannels.set(chat.id,current.lastMid);
  openChat(nextChannel()).catch(error);
}
nextButton.onpointerdown=()=>{pressedChannel=nextChannel()};
nextButton.onpointercancel=()=>{pressedChannel=null};
nextButton.onclick=e=>{
  const target=e.detail?pressedChannel:nextChannel();
  pressedChannel=null;
  goToNextChannel(target);
};
function beginPull(){
  if(!atChannelEnd())return;
  const target=nextChannel();
  if(target)pull={target,amount:0};
}
function drawPull(amount){
  if(!atChannelEnd()||pull.target.id!==nextChannel()?.id)return cancelPull();
  if(!pull.amount){
    const ring=pullPreview.querySelector(".pullRing");
    clearPhotos(ring);
    ring.replaceChildren(portrait(pull.target));
    setText(pullPreview.querySelector("b"),chatName(pull.target));
    historyPanel.classList.remove("instant");
    pullPreview.classList.add("active");
    warmRow(pull.target);
  }
  pull.amount=amount;
  const ready=amount>=pullThreshold;
  historyPanel.style.setProperty("--progress",Math.min(1,amount/pullThreshold));
  pullPreview.classList.toggle("ready",ready);
  setText(pullPreview.querySelector("small"),ready?"Отпустите, чтобы открыть":"Потяните вверх");
}
function releasePull(){
  const gesture=pull;
  cancelPull();
  if(gesture?.amount>=pullThreshold)goToNextChannel(gesture.target);
}
function pullSurface(e){
  return !e.target.closest("input,textarea,select,video,audio,pre,.richTable");
}
document.addEventListener("touchstart",e=>{
  cancelPull();
  if(e.touches.length!==1||!sc.contains(e.target)||!pullSurface(e))return;
  beginPull();
  if(pull)pull.start=e.touches[0];
},{capture:true,passive:true});
sc.addEventListener("touchmove",e=>{
  if(!pull?.start)return;
  const point=e.touches[0];
  if(e.touches.length!==1||point.identifier!==pull.start.identifier)return cancelPull();
  const dx=point.clientX-pull.start.clientX,dy=pull.start.clientY-point.clientY;
  if(!pull.amount&&Math.hypot(dx,dy)<6)return;
  if(dy<=0||Math.abs(dx)>dy||!e.cancelable)return cancelPull();
  e.preventDefault();
  drawPull(dy);
},{passive:false});
sc.addEventListener("touchend",e=>{
  if(!pull?.start)return;
  if(e.touches.length||e.changedTouches[0].identifier!==pull.start.identifier)return cancelPull();
  if(pull.amount&&e.cancelable)e.preventDefault();
  releasePull();
},{passive:false});
sc.addEventListener("touchcancel",cancelPull);
sc.addEventListener("wheel",e=>{
  const now=performance.now(),fresh=now-lastWheel>=wheelIdle;
  lastWheel=now;
  // Only a new burst that starts at the end can pull. Ignore the previous scroll's tail.
  if(pull?.start||e.ctrlKey||e.shiftKey||e.altKey||e.metaKey||e.deltaY<=0||
     Math.abs(e.deltaX)>e.deltaY||!pullSurface(e))return cancelPull();
  if(fresh){cancelPull();beginPull()}
  if(!pull)return;
  if(e.cancelable)e.preventDefault();
  clearTimeout(pull.timer);
  drawPull(pull.amount+e.deltaY*(e.deltaMode===1?16:1));
  if(pull)pull.timer=setTimeout(releasePull,160);
},{passive:false});
document.addEventListener("pointerdown",cancelPull,true);
document.addEventListener("keydown",e=>{if(e.key==="Escape")cancelPull()});
document.addEventListener("focusin",e=>{if(e.target.closest("dialog"))cancelPull()});
window.addEventListener("resize",cancelPull);
window.addEventListener("blur",cancelPull);
document.addEventListener("visibilitychange",cancelPull);
// Keep both scroll extremes between batches, even during a quick reversal.
// A history prepend, resize or jump starts a new interval.
let sweep=null;
function trackScroll(){
  if(news||gap||!canRead()||!document.hasFocus()){sweep=null;return}
  const y=sc.scrollTop,h=sc.scrollHeight;
  if(!sweep||sweep.height!==h)sweep={height:h,min:y,max:y};
  sweep.min=Math.min(sweep.min,y);sweep.max=Math.max(sweep.max,y);
}
// A view needs sustained visibility. An explicit feed like is sent immediately.
const seenAfter=320,exposures=new Map(),onScreen=new Set();
let sentViews=new Set();
const feedObserver=new IntersectionObserver(entries=>{
  for(const {target,isIntersecting} of entries){
    if(isIntersecting&&target.isConnected)onScreen.add(target);
    else onScreen.delete(target);
  }
  if(news&&feedMode!=="review"&&canRead()&&document.hasFocus()){
    clearTimeout(viewTimer);viewTimer=0;
    recordFeed();
  }
},{root:sc,threshold:[0,.5,1]});
function stopFeedClock(){
  clearTimeout(viewTimer);viewTimer=0;
  exposures.clear();
}
window.addEventListener("pagehide",stopFeedClock);
function startReading(){
  if(feedMode!=="all"||readingStarted||!canRead()||!document.hasFocus())return;
  readingStarted=true;
  stopFeedClock();
  feedNotice();
  schedule();
}
function recordFeed(){
  if(feedMode==="review")return;
  const area=sc.getBoundingClientRect(),now=performance.now(),top=area.top+(groupTopics()?38:0);
  const h=area.bottom-top;
  let delay=Infinity,lastVisible;
  const references=[];
  for(const el of new Set([...onScreen,...exposures.keys()])){
    const m=el.message,started=exposures.get(el);
    exposures.delete(el);
    if(!el.isConnected||!m?.proof||m.partial||m.ad||m.pendingAd||m.label==="ad"||m.contextOnly||el.classList.contains("replyContext"))continue;
    const rect=el.getBoundingClientRect();
    if(!rect.height)continue;
    const visible=Math.min(rect.bottom,area.bottom)-Math.max(rect.top,top);
    if(visible<=0)continue;
    if(trial&&references.length<20)references.push({source:m.source,mid:m.mid,revision:m.revision});
    if(feedMode==="selected"&&visible>=.5*Math.min(h,rect.height)&&
        (!lastVisible||rect.top>lastVisible.getBoundingClientRect().top))lastVisible=el;
    if(!m.exposed){
      m.exposed=true;
      decide(el,"exposed",!hideHints&&m.picked!=null).catch(error);
    }
    if(!["all","selected"].includes(feedMode)||feedMode==="all"&&!readingStarted||sentViews.has(feedKey(m)))continue;
    if(visible<.5*Math.min(h,rect.height))continue;
    const since=started??now,remaining=seenAfter-(now-since);
    if(remaining>0||rect.bottom>area.bottom+12){
      exposures.set(el,since);
      if(remaining>0)delay=Math.min(delay,remaining);
      continue;
    }
    sentViews.add(feedKey(m));
    decide(el,"seen").catch(error);
  }
  if(trial)updateReferences(references);
  if(lastVisible&&!copiesOf&&!includeRead){
    const {source,mid,revision}=lastVisible.message;
    if(anchor?.source!==source||anchor?.mid!==mid||anchor?.revision!==revision){
      anchor={source,mid,revision};
      api("/api/feed/anchor",{mode:"selected",...anchor}).catch(()=>{});
    }
  }
  if(Number.isFinite(delay))viewTimer=setTimeout(record,Math.ceil(delay));
}
function record(){
  viewTimer=0;
  if(jumping){sweep=null;return}
  if(!canRead()||!document.hasFocus()){sweep=null;stopFeedClock();return}
  if(news)return recordFeed();
  trackScroll();
  const r=sc.getBoundingClientRect();
  const top=sweep?r.top+sweep.min-sc.scrollTop:r.top;
  const bottom=sweep?r.bottom+sweep.max-sc.scrollTop:r.bottom;
  sweep=null;trackScroll();
  const batch=[];
  for(const el of posts.querySelectorAll("article")){
    if(el.classList.contains("replyContext"))continue;
    const mid=el.dataset.mid||el.dataset.sponsor;
    if(jumpBoundary&&el.dataset.mid&&BigInt(mid)>jumpBoundary)continue;
    const key=el.dataset.source+"/"+mid;
    // Reading any later Telegram message advances the whole inbox boundary.
    if(el.message?.partial){
      if(chat&&Number(mid)>readThrough)break;
      continue;
    }
    if(chat&&lastSeen.has(key))continue;
    const b=el.getBoundingClientRect();
    const visible=el.dataset.sponsor?Math.min(b.bottom,r.bottom)-Math.max(b.top,r.top):
      Math.min(b.bottom,bottom)-Math.max(b.top,top);
    if(visible<=0||visible<(el.dataset.sponsor?b.height:Math.min(b.height,r.height)*.6))continue;
    if((news||el.dataset.sponsor)&&b.bottom>r.bottom+12)continue;
    if(chat&&!gap&&(el.dataset.sponsor||el.dataset.source===chat.id)){
      lastSeen.add(key);
      if(el.dataset.sponsor)api("/api/visible/"+chat.id+"/"+mid,{}).catch(()=>lastSeen.delete(key));
      else batch.push({key,ids:el.message?.parts?.map(x=>x.mid)||[mid]});
    }
  }
  while(batch.length){
    const chunk=[],id=epoch;
    let size=0;
    while(batch.length&&(!chunk.length||size+batch[0].ids.length<=100)){
      size+=batch[0].ids.length;chunk.push(batch.shift());
    }
    const ids=chunk.flatMap(x=>x.ids),cid=chat.id;
    const visible=chat.active?writeFeed:api;
    visible("/api/visible/"+cid+"/"+ids.at(-1)+"?topic="+(topic?.id||0)+"&parts="+ids.join(","),{})
      .catch(()=>{
        if(epoch===id)for(const item of chunk)lastSeen.delete(item.key);
        if(passedChannels.get(cid)===ids.at(-1)){
          passedChannels.delete(cid);
          syncNextChannel();
        }
      });
  }
}
let scrollIntent=0,lastScroll=0,scrollFrame=0,lastPreload=0,feedPrefetch;
function nearEdge(){
  scrollFrame=0;
  if(!canRead())return;
  if(chat?.channel)syncJump();
  if(news&&groupTopics()&&document.hasFocus()){
    clearTimeout(viewTimer);viewTimer=0;
    recordFeed();
  }
  if(performance.now()-lastPreload>180)preload();
  if(loading||jumping)return;
  const h=sc.clientHeight,top=sc.scrollTop,bottom=sc.scrollHeight-h-top;
  if(news){
    const id=epoch;
    if(bottom<Math.max(3*h,700)&&feedCursor&&!ui("moreFeed")?.dataset.retry&&!feedPrefetch)
      feedPrefetch=setTimeout(()=>{
        feedPrefetch=0;
        if(id===epoch&&canRead()&&sc.scrollHeight-sc.scrollTop-sc.clientHeight<Math.max(3*sc.clientHeight,700))
          moreTimeline(id).catch(error);
      },100);
    return;
  }
  if(!chat)return;
  const after=!end&&!afterStalled&&bottom<h*(scrollIntent<0 ? .5 : 1.75);
  const before=!topEnd&&top<h*(scrollIntent>0 ? .5 : 1.75);
  if(before&&(!after||scrollIntent<0))page("before").catch(error);
  else if(after)page("after").catch(error);
}
function schedule(){
  clearTimeout(settle);
  if(!canRead()){sweep=null;stopFeedClock();pauseVideos();return}
  settle=setTimeout(preload,85);
  if(!viewTimer)viewTimer=setTimeout(record,60);
  if(!scrollFrame)scrollFrame=requestAnimationFrame(nearEdge);
}
sc.addEventListener("scroll",()=>{
  if(listening)placeListening();
  if(pull&&!atChannelEnd())cancelPull();
  if(sc.scrollTop!==lastScroll){
    scrollIntent=Math.sign(sc.scrollTop-lastScroll);
    if(!jumping)jumpBoundary=0n;
  }
  lastScroll=sc.scrollTop;
  trackScroll();schedule();
},{passive:true});
window.addEventListener("resize",()=>{placeListening();sweep=null;schedule()});
window.addEventListener("focus",schedule);
window.addEventListener("blur",()=>{sweep=null;stopFeedClock()});
document.addEventListener("visibilitychange",()=>{
  if(document.hidden)stopLockedMedia();
  if(document.hidden){aheadPage=null;openings.clear();cancelRowTap()}
  if(!document.hidden)watchUnread();
  if(document.hidden)for(const v of document.querySelectorAll("video"))stopVideo(v);
  schedule();
});
setInterval(()=>{
  if(!entered||document.hidden||news||picker.open||viewer.open||contextBox.open||drag)return;
  refresh().catch(()=>{});
  if(chat&&(end||afterStalled)&&canRead()&&sc.scrollHeight-sc.clientHeight-sc.scrollTop<150)page("after").catch(()=>{});
},30000);
const picker=ui("picker"),pickerBody=ui("pickerBody"),topicButton=ui("topics");
let topic=null,dialogRun=0;
const icons=new Map(),pendingIcons=new Map(),iconQueue=new Set();
let iconBytes=0,scrollDirection=1,lastTop=0,iconFrame=0;
const chatList=ui("chats");
chatList.addEventListener("scroll",()=>{
  cancelRowTap();
  warmNearby();
  if(lastTop!==chatList.scrollTop)scrollDirection=chatList.scrollTop>lastTop?1:-1;
  lastTop=chatList.scrollTop;
  if(!iconFrame)iconFrame=requestAnimationFrame(()=>{iconFrame=0;fillIcons()});
},{passive:true});
function forgetIcon(key){
  const hit=icons.get(key);
  if(!hit)return;
  URL.revokeObjectURL(hit.url);iconBytes-=hit.size;icons.delete(key);
}
function cachedIcon(img){
  const path=img.dataset.photo,hit=icons.get(path);
  if(!hit)return false;
  icons.delete(path);icons.set(path,hit);
  img.src=hit.url;return true;
}
function stopObservingIcon(img){
  (img.inList?listPhotos:photoLoader).unobserve(img);
  iconQueue.delete(img);
}
function fillIcons(){
  if(!iconQueue.size||pendingIcons.size>=4)return;
  const top=chatList.scrollTop,height=chatList.clientHeight,queue=[];
  for(const img of iconQueue){
    if(!img.isConnected){stopObservingIcon(img);continue}
    let rank=0;
    if(img.inList){
      if(!height)continue;
      const below=img.listTop-top-height,above=top-img.listBottom;
      const ahead=scrollDirection>0?below:above,behind=scrollDirection>0?above:below;
      if(ahead>height*1.5||behind>height*.5)continue;
      rank=Math.max(0,ahead,behind*3);
    }
    queue.push({img,rank});
  }
  for(const {img} of queue.sort((a,b)=>a.rank-b.rank)){
    if(pendingIcons.size>=4)break;
    stopObservingIcon(img);
    const path=img.dataset.photo;
    if(!pendingIcons.has(path)){
      if(cachedIcon(img))continue;
      pendingIcons.set(path,fetch(path,{cache:"no-store",priority:"low"}).then(async r=>{
        if(!r.ok)throw Error();
        const blob=await r.blob(),url=URL.createObjectURL(blob);
        icons.set(path,{url,size:blob.size});iconBytes+=blob.size;
        while(icons.size>2500||iconBytes>32*1024*1024)forgetIcon(icons.keys().next().value);
        return url;
      }).finally(()=>{pendingIcons.delete(path);fillIcons()}));
    }
    pendingIcons.get(path)?.then(url=>{if(img.isConnected)img.src=url}).catch(()=>img.remove());
  }
}
function queueIcons(entries){
  const top=chatList.scrollTop,origin=chatList.getBoundingClientRect().top;
  for(const {target:img,isIntersecting,boundingClientRect:rect} of entries){
    if(!isIntersecting||!img.isConnected){iconQueue.delete(img);continue}
    if(img.inList){
      img.listTop=top+rect.top-origin;
      img.listBottom=top+rect.bottom-origin;
    }
    if(cachedIcon(img))stopObservingIcon(img);
    else iconQueue.add(img);
  }
  fillIcons();
}
const photoLoader=new IntersectionObserver(queueIcons,{rootMargin:"60px"});
const listPhotos=new IntersectionObserver(queueIcons,{root:chatList,rootMargin:"1800px 0px"});
function portrait(c,inList=false){
  const el=create("span",c.saved?"★":Array.from(c.name||"?")[0],"avatar");
  el.setAttribute("aria-hidden","true");
  if(c.avatar&&c.id){
    const img=create("img");img.alt="";img.decoding="async";
    img.inList=inList;img.dataset.photo=portal.media("/media/avatar/"+c.id+"/"+c.avatar);
    img.onload=()=>img.classList.add("loaded");
    img.onerror=()=>{
      if(icons.get(img.dataset.photo)?.url===img.src)forgetIcon(img.dataset.photo);
      img.remove();
    };
    el.append(img);
    if(!cachedIcon(img))(inList?listPhotos:photoLoader).observe(img);
  }
  return el;
}
function clearPhotos(parent){
  for(const node of parent.querySelectorAll(".loadRich"))richLoader.unobserve(node);
  if(parent.matches("article[data-mid]")){menuLoader.unobserve(parent);menuQueue.delete(parent)}
  for(const node of parent.querySelectorAll("article[data-mid]")){menuLoader.unobserve(node);menuQueue.delete(node)}
  for(const node of parent.querySelectorAll(".quote")){replyLoader.unobserve(node);replyQueue.delete(node)}
  for(const img of parent.querySelectorAll("[data-photo]"))stopObservingIcon(img);
}
function heading(c){
  const old=ui("bar").querySelector(".avatar");
  if(old){clearPhotos(old);old.remove()}
  if(c)ui("bar").insertBefore(portrait(c),ui("bar").querySelector("div"));
}
function chatName(c){return c.saved?"Избранное":c.name}
function pagedList(node,rows,render,key){
  const preserve=key&&node.listKey===key;
  const top=preserve?node.scrollTop:0,extent=preserve?node.childElementCount:0;
  node.listKey=key;
  clearPhotos(node);node.replaceChildren();
  let i=0;
  const next=()=>{
    const chunk=rows.slice(i,i+60);i+=chunk.length;node.append(...chunk.map(render));
  };
  do{next()}while(i<rows.length&&i<extent);
  node.scrollTop=top;
  const nearEnd=()=>node.scrollHeight-node.scrollTop-node.clientHeight<360;
  node.onscroll=()=>{if(i<rows.length&&nearEnd())next()};
  return more=>{rows.push(...more);if(i<rows.length&&(i<60||nearEnd()))next()};
}
function dialog(title,back){
  pauseVideos();
  picker.classList.remove("palette");
  stopFeedClock();
  const id=++dialogRun;
  clearPhotos(pickerBody);pickerBody.replaceChildren();ui("dialogTitle").textContent=title;
  ui("goBack").hidden=!back;ui("goBack").onclick=back||null;
  ui("problem").textContent="";
  if(!picker.open)picker.showModal();
  ui("close").focus();
  return id;
}
let feedTrigger=null;
function feedPanel(title,trigger){
  feedTrigger=trigger;
  dialog(title);
  const body=create("div",null,"feedPanel");
  pickerBody.append(body);
  return body;
}
picker.addEventListener("click",e=>{
  if(e.target!==picker||!feedTrigger)return;
  const r=picker.getBoundingClientRect();
  if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)picker.close();
});
picker.addEventListener("close",()=>{
  if(picker.open)return;
  if(feedTrigger?.isConnected)feedTrigger.focus({preventScroll:true});
  feedTrigger=null;
});
ui("close").onclick=()=>picker.close();
picker.onclose=()=>{if(picker.open)return;picker.classList.remove("palette");dialogRun++;clearPhotos(pickerBody);pickerBody.replaceChildren();schedule()};
function warn(e){
  ui("problem").textContent=e.message&&e.message!=="Request failed"?e.message:"Telegram не смог выполнить запрос. Проверь доступ и повтори.";
}
function searchBox(label){
  const input=create("input");input.type="search";input.placeholder=label;input.setAttribute("aria-label",label);
  pickerBody.append(input);
  if(!matchMedia("(pointer:coarse)").matches)input.focus();
  return input;
}
let forum=null,threadRun=0,forumScrollTop=0;
function hideTopics(){
  const restore=!!forum;
  threadRun++;forum=null;ui("threadPanel").hidden=true;ui("list").classList.remove("drilled");
  if(sendContext)composer.hidden=false;
  ui("search").hidden=false;
  if(restore)chatList.scrollTop=forumScrollTop;
}
function selectTopic(){
  for(const b of ui("threads").querySelectorAll("[data-topic]")){
    b.classList.toggle("selected",forum?.id===chat?.id&&Number(b.dataset.topic)===(topic?.id||0));
  }
}
function syncTopics(c){
  if(!forum||c?.id!==forum.id||!c.topicUnread)return;
  forum.topicUnread=c.topicUnread;
  for(const b of ui("threads").querySelectorAll(".choice[data-topic]")){
    const count=c.topicUnread[b.dataset.topic]||0;
    b.topic.unread=count;
    let badge=b.querySelector("em");
    if(!count)badge?.remove();
    else if(badge)setText(badge,String(count));
    else b.append(create("em",count));
  }
}
function topics(c,choose,back,browse=false){
  const id=browse?++threadRun:dialog("Темы · "+chatName(c),back);
  const current=()=>id===(browse?threadRun:dialogRun);
  const input=browse?ui("threadSearch"):searchBox("Поиск по темам");
  const list=browse?ui("threads"):create("div",null,"choices");
  if(!browse)pickerBody.append(list);
  input.value="";
  let cursor="",timer,request=0;
  async function load(fresh){
    if(!current())return;
    const stamp=++request;
    if(fresh){
      cursor="";list.replaceChildren();
      if(browse){
        const all=button("Все сообщения группы",()=>choose(null),"allTopics");
        all.dataset.topic="0";list.append(all);
      }
    }
    const more=button("Загружаем темы…",()=>{more.remove();load(false)});more.disabled=true;
    const previous=c.topicUnread;
    const initial=browse&&fresh&&!input.value;
    const slot=initial?opening(c):null;
    const cached=initial&&(c.topicPage||slot?.page);
    const currentPage=()=>current()&&stamp===request;
    function render(page){
      if(cached)list.querySelectorAll(":scope > :not(.allTopics)").forEach(node=>node.remove());
      more.remove();
      for(const t of page.topics){
        if(list.querySelector('[data-topic="'+t.id+'"]'))continue;
        const row=button("",()=>choose(t),"choice");row.dataset.topic=t.id;
        const title=create("b",t.name),text=create("small",t.preview||(t.general?"Общая":"Тема"));
        const status=t.hidden?"Скрытая":t.closed?"Закрыта":"";
        if(status)text.textContent=status+(t.preview?" · "+t.preview:"");
        row.append(create("span",t.general?"#":Array.from(t.name)[0],"avatar"),title,text);
        if(browse){
          row.topic=t;
          if(previous!==c.topicUnread&&c.topicUnread)t.unread=c.topicUnread[t.id]||0;
          if(t.date)row.append(create("time",new Date(t.date*1000).toLocaleTimeString("ru",{hour:"2-digit",minute:"2-digit"})));
          if(t.unread)row.append(create("em",t.unread));
        }
        if(!browse&&t.hidden)row.disabled=true;
        list.append(row);
      }
      cursor=page.next;
      if(cursor){more.disabled=false;more.textContent="Ещё темы";list.append(more)}
      if(!list.querySelector('[data-topic]:not([data-topic="0"])')&&!cursor)list.append(create("p","Темы не найдены","empty"));
      if(browse)selectTopic();
    }
    if(cached)render(cached);
    const delay=setTimeout(()=>{if(currentPage()&&!cached)list.append(more)},300);
    try{
      const page=(!cached&&slot?await slot.request:null)||
        await api("/api/topics/"+c.id+"?query="+encodeURIComponent(input.value)+"&cursor="+(initial?"":cursor));
      if(!currentPage())return;
      if(initial){
        c.topicPage=page;
        if(cached&&JSON.stringify(page)===JSON.stringify(cached))return;
      }
      render(page);
    }catch(e){if(currentPage()&&!cached){
      list.append(more);
      if(browse){more.textContent="Не удалось загрузить темы · Повторить";more.disabled=false}
      else{more.remove();warn(e)}
    }}finally{clearTimeout(delay)}
  }
  input.oninput=()=>{request++;clearTimeout(timer);timer=setTimeout(()=>load(true),220)};
  load(true);
}
function browseTopics(c){
  // Hiding the search field increases the viewport and can clamp the list at its end.
  if(!forum)forumScrollTop=chatList.scrollTop;
  forum=c;
  if(c.id!==chat?.id)composer.hidden=true;
  ui("forumName").textContent=c.name;
  ui("list").classList.add("drilled");ui("search").hidden=true;ui("threadPanel").hidden=false;
  if(matchMedia("(max-width:760px)").matches){pauseVideos();ui("workspace").classList.remove("opened")}
  ui("threadBack").focus({preventScroll:true});
  topics(c,t=>openChat(c,t,true),null,true);
}
ui("threadBack").onclick=()=>{
  const row=ui("chats").querySelector('[data-cid="'+forum?.id+'"]');
  hideTopics();row?.focus({preventScroll:true});
};
ui("threadPanel").onkeydown=e=>{if(e.key==="Escape"&&!ui("threadSearch").value)ui("threadBack").click()};
let topicSwipe=null;
const topicPanel=ui("threadPanel");
topicPanel.addEventListener("touchstart",e=>{
  topicSwipe=e.touches.length===1&&!e.target.closest("input")?e.touches[0]:null;
},{passive:true});
topicPanel.addEventListener("touchmove",e=>{
  if(!topicSwipe)return;
  const point=e.touches[0];
  if(e.touches.length!==1||Math.abs(point.clientY-topicSwipe.clientY)>Math.abs(point.clientX-topicSwipe.clientX))
    topicSwipe=null;
},{passive:true});
topicPanel.addEventListener("touchcancel",()=>{topicSwipe=null});
topicPanel.addEventListener("touchend",e=>{
  const start=topicSwipe;
  topicSwipe=null;
  if(!start||e.touches.length||!forum)return;
  const point=e.changedTouches[0];
  const dx=point.clientX-start.clientX,dy=point.clientY-start.clientY;
  if(dx<64||dx<Math.abs(dy)*1.5)return;
  if(e.cancelable)e.preventDefault();
  ui("threadBack").click();
},{passive:false});
topicButton.onclick=()=>browseTopics(chat);
function formatted(m,tag="p"){
  const p=create(tag),text=m.body||"",tokens=m.entities||[];
  const tags={Bold:"b",Italic:"i",Code:"code",Pre:"code",PreCode:"code",Underline:"u",Strikethrough:"s",BlockQuote:"q",ExpandableBlockQuote:"q",Marked:"mark",Subscript:"sub",Superscript:"sup"};
  const points=[...new Set([0,text.length,...tokens.flatMap(t=>[t.offset,t.offset+t.length])])].sort((a,b)=>a-b);
  for(let i=1;i<points.length;i++){
    const start=points[i-1],end=points[i];
    let node=document.createTextNode(text.slice(start,end));
    for(const t of tokens){
      if(start<t.offset||end>t.offset+t.length)continue;
      const type=t.type["@type"].slice("textEntityType".length);
      let wrap;
      if(tags[type])wrap=create(tags[type]);
      if(type==="Spoiler"){
        wrap=button("",btn=>btn.replaceWith(...btn.childNodes),"spoiler");
        wrap.setAttribute("aria-label","Показать скрытый текст");
      }
      if(type==="Url"||type==="TextUrl"||type==="Mention"){
        const raw=text.slice(t.offset,t.offset+t.length);
        const href=t.type.url||(type==="Mention"?"https://t.me/"+raw.slice(1):raw);
        try{
          const url=new URL(/^[a-z][\w+.-]*:/i.test(href)?href:"https://"+href);
          if(["http:","https:"].includes(url.protocol)){
            wrap=create("a");wrap.href=url.href;wrap.target="_blank";wrap.rel="noreferrer noopener";
            if(type==="TextUrl")wrap.onclick=e=>{if(!confirm("Перейти на "+url.hostname+"?"))e.preventDefault()};
          }
        }catch{}
      }
      if(wrap){wrap.append(node);node=wrap}
    }
    p.append(node);
  }
  return p;
}
const selectionBar=ui("selectionBar");
let selection=null;
function mountSelection(el){
  const m=el.message,label=create("label",null,"pickMessage"),box=create("input");
  el.tabIndex=-1;
  for(const child of el.children)child.inert=true;
  box.type="checkbox";box.checked=selection===el;
  box.disabled=!menuRights(m)?.forward;
  const hint=el.querySelector(".spoiler")?"Скрытый текст":m.body?.slice(0,90)||"Вложение";
  box.setAttribute("aria-label",[el.sender.name,el.querySelector("time").textContent,hint].join(" · "));
  box.onchange=syncSelection;
  label.append(box);el.append(label);
}
function syncSelection(){
  if(!selection)return;
  const chosen=[];
  let count=0;
  for(const box of posts.querySelectorAll(".pickMessage input")){
    const m=box.closest("article").message;
    box.disabled=!!chat.protected||!menuRights(m)?.forward;
    if(box.disabled)box.checked=false;
    if(box.checked){chosen.push(m);count+=m.parts?.length||1}
  }
  if(!chosen.length){endSelection();return}
  ui("selectionCount").textContent="Выбрано · "+chosen.length;
  ui("forwardSelection").disabled=count>100;
  if(count>100)ui("selectionCount").textContent=count+" из 100";
  return chosen;
}
function startSelection(el){
  if(selection||!el.isConnected||chat.protected||!menuRights(el.message)?.forward)return;
  prepareRecipients()?.catch(()=>{});
  replyIntent++;
  selection=el;
  for(const node of posts.querySelectorAll(".bubble"))mountSelection(node);
  selectionBar.hidden=false;syncSelection();
  el.querySelector(".pickMessage input")?.focus({preventScroll:true});
}
function endSelection(focus=true){
  if(!selection)return;
  const anchor=selection;
  selection=null;selectionBar.hidden=true;
  for(const label of posts.querySelectorAll(".pickMessage")){
    const el=label.parentElement;
    label.remove();
    for(const child of el.children)child.inert=false;
    if(el.message.interactive)el.tabIndex=0;else el.removeAttribute("tabindex");
  }
  if(focus)(anchor.isConnected?anchor:sc).focus({preventScroll:true});
}
ui("cancelSelection").onclick=()=>endSelection();
ui("forwardSelection").onclick=()=>{
  const chosen=syncSelection();
  if(chosen?.length&&!ui("forwardSelection").disabled)forwardFrom(chosen[0],false,false,chosen);
};
document.addEventListener("keydown",e=>{
  if(selection&&e.key==="Escape"&&!picker.open&&!viewer.open&&!contextBox.open)endSelection();
});
// Directory hints only. Preview and confirmation still validate the actual destination.
let recipients=[],recipientRequest=null,recipientExpiry=0,directoryVersion=0,recipientVersion=0;
function prepareRecipients(force=false){
  if(recipientRequest)return recipientRequest;
  if(!force&&recipients.length&&Date.now()<recipientExpiry)return;
  const partial=directory?.loading,version=directoryVersion;
  recipientRequest=api("/api/chats?folder=targets").then(d=>{
    recipients=d.chats;
    recipientVersion=version;
    recipientExpiry=Date.now()+(partial?2000:60000);
  }).finally(()=>{recipientRequest=null});
  return recipientRequest;
}
function knownRecipients(){
  if(recipients.length&&recipientVersion===directoryVersion)return recipients;
  const known=new Map(recipients.map(c=>[c.id,c]));
  for(const c of directory?.chats||[]){
    if(c.saved||!c.positions||Object.values(c.positions).some(Boolean))known.set(c.id,c);
  }
  return [...known.values()].sort((a,b)=>Number(!!b.saved)-Number(!!a.saved));
}
function forwardFrom(m,single=false,select=false,batch=null,story=null){
  const related=batch||(single?[m]:[...posts.querySelectorAll("article[data-mid]:not(.replyContext)")].map(el=>el.message).filter(x=>x?.source===m.source));
  const selected=new Set(batch?batch.map(x=>x.mid):[m.mid]);
  const origin=selection;
  function selectMore(){
    dialog("Выбери сообщения",()=>destinations());
    const list=create("div",null,"choices");pickerBody.append(list);
    for(const item of related){
      const row=create("label",null,"pickRow"),box=create("input");box.type="checkbox";box.checked=selected.has(item.mid);
      row.append(box,create("span",item.body||item.kind.replace("message","")));
      box.onchange=()=>{
        if(box.checked)selected.add(item.mid);else selected.delete(item.mid);
        next.disabled=!selected.size||selected.size>100;
        next.textContent="Выбрать адресата · "+selected.size;
      };
      list.append(row);
    }
    const next=button("Выбрать адресата · "+selected.size,destinations,"primary");
    next.disabled=!selected.size||selected.size>100;
    pickerBody.append(next);
  }
  async function destinations(query=""){
    const id=dialog("Переслать",story?.edit);
    const input=searchBox("Найти канал, группу или чат");
    if(typeof query==="string")input.value=query;
    if(!story&&!batch&&related.length>1)pickerBody.append(button("Выбрать сообщения · "+selected.size,()=>{
      if(!chat||chat.channel)return selectMore();
      const el=posts.querySelector('[data-mid="'+m.mid+'"]');
      picker.close();if(el)startSelection(el);
    },"pickMore"));
    const list=create("div",null,"choices");pickerBody.append(list);
    let rows=knownRecipients(),matches,append,pending=false,checked=false;
    const filter=()=>{
      const text=input.value.trim().toLowerCase();
      return rows.filter(c=>(chatName(c)+" "+c.name).toLowerCase().includes(text));
    };
    function render(found){
      matches=found;
      append=pagedList(list,matches,c=>{
        const row=button("",()=>c.forum?topics(c,t=>preview(c,t),destinations):preview(c),"choice");
        row.dataset.recipient=c.id;
        row.append(portrait(c),create("b",chatName(c)),create("small",c.forum?"Группа с темами  ›":c.channel?"Канал":c.group?"Группа":c.saved?"Личные заметки":"Чат"));
        return row;
      },"recipients:"+input.value);
      if(!matches.length){
        if(!checked)update(prepareRecipients(true));
        list.append(create("p",pending?"Ищем в остальных чатах…":"Ничего не найдено","empty"));
      }
    }
    input.oninput=()=>render(filter());
    async function update(request){
      if(!request)return;
      checked=pending=true;
      try{
        await request;
        pending=false;
        if(id!==dialogRun||!picker.open)return;
        rows=knownRecipients();
        if(!matches.length)return input.oninput();
        // Keep the order under the pointer, replacing stale metadata only when necessary.
        const fresh=new Map(filter().map(c=>[c.id,c]));
        const kept=[];
        let changed=false;
        for(const old of matches){
          const c=fresh.get(old.id);
          if(!c||["name","avatar","forum","saved","channel","group"].some(k=>c[k]!==old[k]))changed=true;
          if(c)kept.push(c);
          fresh.delete(old.id);
        }
        if(!changed)return append([...fresh.values()]);
        const focused=document.activeElement.dataset.recipient;
        render([...kept,...fresh.values()]);
        if(focused)([...list.children].find(b=>b.dataset.recipient===focused)||ui("close")).focus({preventScroll:true});
      }catch(e){
        pending=false;
        if(id!==dialogRun||!picker.open)return;
        if(e.status===401)return error(e);
        list.querySelector(".empty")?.remove();
        ui("problem").textContent="Не удалось обновить список. ";
        ui("problem").append(button("Повторить",()=>destinations(input.value)));
      }
    }
    update(prepareRecipients());
    input.oninput();
  }
  async function preview(c,t){
    const id=dialog("Предпросмотр",()=>c.forum?topics(c,x=>preview(c,x),destinations):destinations());
    const payload={source:m.source,mids:related.filter(item=>selected.has(item.mid)).flatMap(item=>(item.parts||[item]).map(x=>x.mid)),target:c.id,topic:t?.id||0};
    if(single)payload.single=true;
    pickerBody.append(create("p","Проверяем права и оригиналы…","empty"));
    try{
      const data=story?await api("/api/story/preview",{originals:story.originals,article:story.text,target:c.id,topic:t?.id||0}):await api("/api/forward/preview",payload);
      if(id!==dialogRun)return;
      const target=create("div",null,"choice");
      target.append(portrait(c),create("b",data.target+(data.topic?" → "+data.topic:"")),create("small","Отправитель · "+data.sender));
      const list=create("div",null,"choices preview");
      if(data.article)list.append(create("article",data.article,"draftArticle"));
      else if(!story)list.append(create("small","Из чата · "+data.source));
      for(const item of data.article?[]:data.items){
        const box=create("article");
        if(story)box.append(create("b",item.name));
        forwardLabel(box,item.forwarded);mountMedia(box,item,true);captions(box,item);list.append(box);
      }
      const oneAlbum=data.items.length===1&&data.items[0].parts;
      const send=button(data.article?"Опубликовать статью":oneAlbum?"Переслать альбом · "+data.count:"Переслать · "+data.items.length,async()=>{
        if(send.disabled)return;
        send.disabled=true;ui("goBack").hidden=true;
        send.textContent="Отправляем…";
        let response;
        try{
          response=await api("/api/forward/confirm",{ticket:data.ticket});
          for(let j=0;j<10&&response.states.some(s=>s==="pending"||s==="checking");j++){
            await new Promise(r=>setTimeout(r,900));
            response=await api("/api/forward/status",{ticket:data.ticket});
          }
        }catch(e){
          if(id===dialogRun){
            send.textContent="Отправка остановлена";
            if(e.status===409)warn(e);
            else ui("problem").textContent="Нет подтверждения. Перед повтором проверь чат адресата.";
          }
          return;
        }
        const n=response.states.filter(s=>s==="sent").length;
        if(n===data.count){
          if(id===dialogRun&&picker.open){
            picker.close();
            if(batch&&selection===origin)endSelection();
          }
          toast("Переслано · "+n);return;
        }
        if(id===dialogRun){
          send.textContent="Подтверждено "+n+" из "+data.count;
          ui("problem").textContent=response.states.map((s,i)=>(i+1)+" — "+(s==="sent"?"отправлено":s==="failed"||s==="skipped"?"не отправлено":"проверь чат")).join(", ");
        }
      },"primary");
      pickerBody.replaceChildren(target,list,send);
    }catch(e){if(id===dialogRun){pickerBody.replaceChildren();warn(e)}}
  }
  return select?selectMore():destinations();
}

const composer=ui("composer"),inputText=ui("messageText"),sendText=ui("sendText");
const drafts=new Map();
let sendContext=null,replyIntent=0;
function renderDraftReply(){
  const box=ui("replyDraft"),reply=sendContext?.draft.reply;
  box.hidden=!reply;box.replaceChildren();
  if(!reply)return;
  const quote=create("div",null,"quote"),cancel=button("×",()=>chooseReply(null));
  cancel.setAttribute("aria-label","Отменить ответ");cancel.disabled=!!sendContext.draft.busy;
  fillQuote(quote,reply);box.append(quote,cancel);
}
function chooseReply(m){
  replyIntent++;
  if(!sendContext||sendContext.draft.busy||composer.hidden)return;
  const {draft,key,address}=sendContext;
  if(m&&m.source!==address.target)return;
  const bottom=sc.scrollHeight-sc.scrollTop-sc.clientHeight<8;
  draft.reply=m?{mid:m.first||m.mid,author:chat.channel?chatName(chat):m.out?"Вы":m.author?.name||chatName(chat),
    text:m.body||({messagePhoto:"Фото",messageVideo:"Видео",messageAnimation:"GIF",messageVideoNote:"Видеосообщение",
      messageVoiceNote:"Голосовое сообщение",messageAudio:"Аудио",messageSticker:"Стикер"})[m.kind]||"Вложение"}:null;
  draft.request=null;draft.notice="";ui("sendInfo").textContent="";
  if(draft.text||draft.reply)drafts.set(key,draft);else drafts.delete(key);
  renderDraftReply();inputText.focus({preventScroll:true});
  if(bottom)sc.scrollTop=sc.scrollHeight;
}
function resizeText(){
  inputText.style.height="auto";
  inputText.style.height=Math.min(inputText.scrollHeight,160)+"px";
  sendText.disabled=!sendContext||sendContext.draft.busy||!inputText.value.trim();
}
async function prepareComposer(id,c,tid){
  if(c.forum&&!tid)return;
  const address={target:c.id,topic:tid};
  const key=c.id+"/"+tid;
  try{
    const data=await api("/api/compose",address);
    if(epoch!==id||!data.stamp)return;
    const draft=drafts.get(key)||{text:""};
    sendContext={address,key,draft,data,id};
    const atBottom=sc.scrollHeight-sc.scrollTop-sc.clientHeight<8;
    composer.hidden=!!forum&&forum.id!==c.id;
    inputText.value=draft.text;
    renderDraftReply();
    inputText.readOnly=!!draft.busy;
    inputText.placeholder=c.channel?"Публикация…":"Сообщение…";
    ui("sendInfo").textContent=draft.notice||"";
    resizeText();if(atBottom)sc.scrollTop=sc.scrollHeight;
  }catch(e){
    if(epoch!==id)return;
    if(e.status===409){ui("desc").textContent=e.message;return}
    composer.hidden=false;inputText.readOnly=true;inputText.value="";sendText.disabled=true;
    ui("sendInfo").replaceChildren(button("Повторить проверку прав",()=>prepareComposer(id,c,tid)));
  }
}
inputText.oninput=()=>{
  if(!sendContext)return;
  const {key,draft}=sendContext;
  draft.text=inputText.value;draft.request=null;draft.notice="";
  ui("sendInfo").textContent="";
  if(draft.text||draft.reply)drafts.set(key,draft);else drafts.delete(key);
  resizeText();
};
inputText.onkeydown=e=>{
  if(e.key==="Escape"&&sendContext?.draft.reply&&!e.isComposing){e.preventDefault();chooseReply(null)}
  if(e.key==="Enter"&&!e.shiftKey&&!e.isComposing){e.preventDefault();if(!sendText.disabled&&!e.repeat)composer.requestSubmit()}
};
composer.onsubmit=async e=>{
  e.preventDefault();
  const ctx=sendContext;
  if(!ctx||selection||composer.hidden||ctx.draft.busy||!ctx.draft.text.trim())return;
  replyIntent++;
  const {draft,key,address,data}=ctx;
  if(Array.from(draft.text).length>data.limit){ui("sendInfo").textContent="Лимит сообщения · "+data.limit;return}
  draft.busy=true;inputText.readOnly=true;sendText.disabled=true;renderDraftReply();
  ui("sendInfo").textContent="Отправляем…";
  draft.request??=crypto.randomUUID().replaceAll("-","");
  let success=false;
  try{
    let result=await api("/api/send",{...address,stamp:data.stamp,text:draft.text,request_id:draft.request,reply_id:draft.reply?.mid});
    const ticket=result.ticket;
    for(let i=0;i<12&&["pending","checking"].includes(result.states[0]);i++){
      await new Promise(r=>setTimeout(r,800));
      result=await api("/api/forward/status",{ticket});
    }
    success=result.states[0]==="sent";
    if(success){
      draft.text="";draft.request=null;draft.reply=null;draft.notice="";drafts.delete(key);
    }else if(result.states[0]==="failed"){
      draft.request=null;draft.notice="Telegram отклонил отправку. Текст сохранён.";
    }else draft.notice="Нет подтверждения. Проверь чат перед повтором.";
  }catch(e){
    draft.notice=e.status===409?e.message:"Нет подтверждения. Проверь чат перед повтором.";
  }finally{
    draft.busy=false;
    if(sendContext?.draft===draft){
      ui("sendInfo").textContent=draft.notice||"";
      inputText.readOnly=false;inputText.value=draft.text;renderDraftReply();resizeText();inputText.focus();
      if(success&&sc.scrollHeight-sc.scrollTop-sc.clientHeight<200&&!loading){
        const current=epoch;
        page("after").then(()=>{if(epoch===current)sc.scrollTop=sc.scrollHeight}).catch(error);
      }
    }
  }
};
const viewer=ui("viewer"),canvas=ui("canvas");
let gallery=null;
function lightbox(item,post){
  stopSound();
  pauseVideos();
  stopFeedClock();
  if(item.richParent){
    const doc=item.richParent;
    const slides=doc.blocks.flatMap((b,i)=>/^(image|video)\//.test(b.media?.mime)?[richMedia(doc,b,i)]:[]);
    gallery={slides,context:new Map([[doc.mid,doc]]),revealed:new Set([item.block])};
    viewer.showModal();showMedia(item);return;
  }
  const context=new Map(),items=new Map();
  let contextOnly=news&&feedMode==="review";
  for(const node of posts.querySelectorAll("article[data-mid]")){
    const m=node.message;
    if(m?.source!==item.source||news&&m!==post)continue;
    if(node.classList.contains("replyContext"))contextOnly=true;
    for(const part of m.parts||[m]){
      if(!/^(image|video)\//.test(part.media?.mime))continue;
      context.set(part.mid,m);
      items.set(part.mid,part);
    }
  }
  const keys=[...items.keys()];
  gallery={context,items,contextOnly,source:item.source,tid:topic?.id||0,edge:[keys[0],keys.at(-1)],
    done:[contextOnly,contextOnly],revealed:new Set([item.mid])};
  viewer.showModal();showMedia(item);
}
for(const event of ["play","volumechange"])document.addEventListener(event,e=>{
  const el=e.target;
  if(el.matches("audio,video")&&!el.paused&&!el.muted&&el!==listening?.player)stopSound(el);
},true);
function playButton(el){
  const play=button("",()=>{
    if(el.paused)el.play().catch(()=>{});else el.pause();
  },"playToggle");
  const draw=()=>{
    play.textContent=el.paused?"▶":"❚❚";
    play.setAttribute("aria-label",el.paused?"Воспроизвести":"Пауза");
  };
  el.onplay=el.onpause=draw;draw();
  return play;
}
function videoControls(el){
  el.controls=false;el.defaultMuted=false;el.muted=false;el.playsInline=true;
  const bar=create("div",null,"videoControls");
  const play=playButton(el),sound=soundControl(el,()=>el.muted=!el.muted);
  const position=create("input"),time=create("span");
  position.type="range";position.min=0;position.max=0;position.step="any";
  position.setAttribute("aria-label","Позиция видео");
  position.oninput=()=>el.currentTime=Number(position.value);
  const draw=()=>{
    position.max=Number.isFinite(el.duration)?el.duration:0;
    position.value=el.currentTime;
    time.textContent=mediaTime(el.currentTime)+" / "+mediaTime(Number(position.max));
  };
  el.ontimeupdate=el.ondurationchange=draw;draw();
  el.onclick=()=>play.click();
  bar.append(play,position,time,sound);
  const speed=create("select");
  speed.setAttribute("aria-label","Скорость видео");
  for(const rate of [.5,.75,1,1.25,1.5,2]){
    const option=create("option",rate+"×");
    option.value=rate;option.selected=rate===1;speed.append(option);
  }
  speed.onchange=()=>el.playbackRate=Number(speed.value);
  bar.append(speed);
  if(document.fullscreenEnabled||el.webkitEnterFullscreen){
    const fullscreen=button("⛶",()=>{
      if(document.fullscreenElement)return document.exitFullscreen();
      if(document.fullscreenEnabled)return canvas.requestFullscreen();
      el.webkitEnterFullscreen();
    },"fullscreen");
    fullscreen.setAttribute("aria-label","Полноэкранный режим");
    bar.append(fullscreen);
  }
  canvas.append(bar);
  el.play().catch(()=>{if(el.isConnected&&el.paused)play.focus({preventScroll:true})});
}
function showMedia(item){
  const g=gallery;
  g.item=item;
  ui("mediaStatus").textContent="";
  const m=g.context.get(item.mid)||item;
  const video=item.media.mime.startsWith("video");
  const show=()=>{
    g.revealed.add(item.block??item.mid);
    const el=create(video?"video":"img");
    if(!canExport(m)||!canExport(item))el.setAttribute("controlsList","nodownload");
    if(video){configureVideo(el,item,true)}
    else el.alt="Фотография";
    el.onerror=()=>{if(el.isConnected)canvas.replaceChildren(button("Загрузить ещё раз",show))};
    el.src=attachmentUrl(item);
    canvas.replaceChildren(el);
    if(video){
      if(item.kind==="messageAnimation")playVisible(el);
      else videoControls(el);
    }
  };
  for(const el of canvas.querySelectorAll("video"))unload(el);
  if(item.media.spoiler&&!g.revealed.has(item.block??item.mid))canvas.replaceChildren(button("Показать вложение",show));else show();
  const name=m.forwarded?.name||m.name||(chat?.channel?chat.name:m.author?.name)||(m.out?"Вы":chat?.name);
  const date=new Date(item.published*1000).toLocaleString("ru",{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"});
  const group=g.slides?" · "+(g.slides.findIndex(p=>p.block===item.block)+1)+" из "+g.slides.length:
    m.parts?.length?" · "+(m.parts.findIndex(p=>p.mid===item.mid)+1)+" из "+m.parts.length:"";
  ui("mediaMeta").replaceChildren(create("b",(video?"Видео":"Фотография")+group),create("small",[name,date].filter(Boolean).join(" · ")));
  const captions=[];
  if(g.slides){
    for(let i=item.block+1;m.blocks[i]?.kind==="mediaCaption";i++)captions.push(formatted(m.blocks[i]));
  }else{
    const caption=item.body?item:(m.parts||[m]).find(p=>p.body);
    if(caption)captions.push(formatted(caption));
  }
  ui("caption").replaceChildren(...captions);
  const save=ui("saveMedia");
  const allowed=!(news&&feedMode==="review")&&canExport(m)&&canExport(item);
  save.hidden=!allowed||!item.saveable||item.block!=null;
  if(save.hidden)save.removeAttribute("href");
  else save.href=portal.media("/media/download/"+item.source+"/"+item.mid,g.tid);
  ui("shareMedia").hidden=!allowed||item.block!=null||g.contextOnly;
  updateArrows(g);
}
function adjacent(g,side){
  if(g.slides)return g.slides[g.slides.findIndex(p=>p.block===g.item.block)+(side?1:-1)];
  const ids=[...g.items.keys()].sort((a,b)=>Number(a)-Number(b));
  return g.items.get(ids[ids.indexOf(g.item.mid)+(side?1:-1)]);
}
function updateArrows(g){
  [ui("prevMedia"),ui("nextMedia")].forEach((el,i)=>{
    el.disabled=!!g.busy||!!((g.slides||g.done[i])&&!adjacent(g,i));
  });
}
async function moveMedia(side){
  const g=gallery;
  if(!g||g.busy)return;
  if(g.slides){const next=adjacent(g,side);if(next)showMedia(next);return}
  g.busy=true;updateArrows(g);
  try{
    let next=adjacent(g,side);
    for(let page=0;page<5&&!next&&!g.done[side];page++){
      const anchor=g.edge[side];
      ui("mediaStatus").textContent="Поиск вложений…";
      const data=await api("/api/gallery/"+g.source+"/"+anchor+"?newer="+side+"&topic="+g.tid+(!side&&g.inclusive?"&inclusive=true":""));
      if(g!==gallery)return;
      if(!side)g.inclusive=data.inclusive;
      for(const x of data.items)if(!g.items.has(x.mid))g.items.set(x.mid,x);
      const cursor=data.cursor;
      if(!cursor||(side?Number(cursor)<=Number(anchor):Number(cursor)>=Number(anchor)))g.done[side]=true;
      else g.edge[side]=cursor;
      next=adjacent(g,side);
    }
    if(next)showMedia(next);
    else if(!g.done[side])ui("mediaStatus").textContent="Нажми стрелку ещё раз, чтобы продолжить поиск";
    else ui("mediaStatus").textContent=side?"Последнее вложение":"Первое вложение";
  }catch{
    if(g===gallery)ui("mediaStatus").textContent="Не удалось загрузить. Повтори попытку.";
  }finally{g.busy=false;if(g===gallery)updateArrows(g)}
}
ui("prevMedia").onclick=()=>moveMedia(0);
ui("nextMedia").onclick=()=>moveMedia(1);
ui("exitMedia").onclick=()=>viewer.close();
ui("shareMedia").onclick=()=>{
  if(!gallery||ui("shareMedia").hidden)return;
  const item=gallery.item;
  viewer.close();forwardFrom(item,true).catch(error);
};
viewer.onclose=()=>{
  if(viewer.open)return;
  if(document.fullscreenElement===canvas)document.exitFullscreen().catch(()=>{});
  gallery=null;for(const el of canvas.querySelectorAll("video"))unload(el);
  canvas.replaceChildren();schedule();
};
viewer.onkeydown=e=>{
  if(e.target.matches("video,input,select"))return;
  if(e.key==="ArrowLeft"||e.key==="ArrowRight"){e.preventDefault();moveMedia(e.key==="ArrowRight"?1:0)}
};
let touch;
canvas.ontouchstart=e=>{touch=e.touches.length===1&&!e.target.closest(".videoControls")?e.touches[0]:null};
canvas.ontouchend=e=>{
  if(!touch)return;
  const point=e.changedTouches[0],dx=point.clientX-touch.clientX,dy=point.clientY-touch.clientY;
  if(Math.abs(dx)>55&&Math.abs(dx)>Math.abs(dy)*1.6)moveMedia(dx<0?1:0);
  touch=null;
};
let revision=0,checkingChanges=false;
const customEmoji=new Map(),customQueue=new Set();
let customTimer;
function emojiLabel(key){
  const span=create("span",key==="paid"?"⭐":key==="❤"?"❤️":key,"glyph");
  if(key.startsWith("custom:")){
    const id=key.slice(7);
    span.dataset.emoji=id;span.textContent=customEmoji.get(id)||"✧";span.title="Пользовательский эмодзи";
    if(!customEmoji.has(id)){
      customQueue.add(id);
      clearTimeout(customTimer);customTimer=setTimeout(resolveEmoji,100);
    }
  }
  return span;
}
async function resolveEmoji(){
  const ids=Array.from(customQueue).slice(0,100);
  ids.forEach(id=>customQueue.delete(id));
  try{
    const result=await api("/api/emoji/custom",ids);
    for(const [id,value] of Object.entries(result)){
      if(!/^\d+$/.test(id)||!value)continue;
      customEmoji.set(id,value);
      for(const el of document.querySelectorAll('[data-emoji="'+id+'"]'))el.textContent=value;
    }
  }catch{}
  if(customQueue.size)customTimer=setTimeout(resolveEmoji,150);
}
function ref(m){return m.source+"/"+(m.interactionId||m.mid)}
function safeLink(raw){
  try{
    const url=new URL(raw);
    if(["http:","https:"].includes(url.protocol)&&confirm("Открыть ссылку на "+url.hostname+"?")){
      window.open(url.href,"_blank","noopener,noreferrer");
    }
  }catch{toast("Некорректная ссылка")}
}
async function botClick(btn,el,m,keys,b,row,column){
  if(b.kind==="link"){safeLink(b.url);return}
  if(b.kind==="copy"){await navigator.clipboard.writeText(b.copy);toast("Текст скопирован");return}
  if(b.kind==="draft"){
    if(composer.hidden||sendContext?.address.target!==m.source||inputText.readOnly){toast("Открой чат бота для ответа");return}
    insertText(b.text);return;
  }
  if(b.kind!=="callback"){toast("Открой эту кнопку в Telegram");return}
  if(btn.disabled||el.sendingCallback)return;
  el.sendingCallback=true;btn.disabled=true;
  try{
    const answer=await api("/api/buttons/"+ref(m),{revision:keys.revision,row,column});
    if(!el.isConnected)return;
    if(answer.text){
      if(answer.alert||answer.text.length>140)alert(answer.text);else toast(answer.text);
    }
    if(answer.url)safeLink(answer.url);
    await updateArticle(el,m).catch(()=>{});
    if(el.isConnected&&chat&&sc.scrollHeight-sc.scrollTop-sc.clientHeight<180)page("after").catch(()=>{});
  }catch(e){
    if(el.isConnected)toast(e.status===409?e.message:"Нет ответа бота. Проверь чат перед повтором.");
  }finally{el.sendingCallback=false;btn.disabled=false}
}
function renderInteractions(el,m){
  const old=el.querySelector(":scope > .interactions");
  if(old){clearPhotos(old);old.remove()}
  const box=create("div",null,"interactions");
  if(m.reactions?.length){
    const row=create("div",null,"reactions");
    for(const r of m.reactions){
      const b=button("",()=>setReaction(el,m,r.key,!r.chosen),"chip");
      b.setAttribute("aria-pressed",String(r.chosen));
      b.title=r.key==="paid"?"Платные реакции недоступны":(r.chosen?"Снять":"Поставить")+" реакцию в Telegram";
      if(r.key==="paid")b.disabled=true;
      b.append(emojiLabel(r.key));
      if(!chat?.channel&&!news&&r.people?.length&&r.people.length===r.count){
        for(const person of r.people)b.append(portrait(person));
        b.setAttribute("aria-label","Реакция "+r.key+" · "+r.people.map(p=>p.name).join(", "));
      }else b.append(create("span",r.count));
      row.append(b);
    }
    box.append(row);
  }
  const keys=m.keyboard;
  if(keys){
    keys.rows.forEach((buttons,i)=>{
      const row=create("div",null,"botRow");
      buttons.forEach((b,j)=>{
        const btn=button(b.text,btn=>botClick(btn,el,m,keys,b,i,j));
        if(b.kind==="link")btn.append(" ↗");
        if(b.kind==="copy"){
          if(!canExport(m))return;
          btn.title="Скопировать";
        }
        if(b.kind==="unsupported"){btn.disabled=true;btn.title="Доступно в Telegram"}
        row.append(btn);
      });
      box.append(row);
    });
  }
  if(box.children.length)el.insertBefore(box,el.querySelector("footer"));
}
async function setReaction(el,m,key,selected){
  if(el.reacting||!el.isConnected)return;
  el.reacting=true;
  try{
    const data=await api("/api/reactions/"+ref(m),{key,selected});
    if(el.isConnected){
      m.reactions=data.reactions;renderInteractions(el,m);
      if(data.reactions.some(r=>r.key===key&&r.chosen)!==selected){
        setTimeout(()=>updateArticle(el,m).catch(()=>{}),700);
      }
    }
  }catch(e){toast(e.status===409?e.message:"Не удалось изменить реакцию в Telegram")}
  finally{el.reacting=false}
}
async function pickReaction(el,m){
  const id=dialog("Реакции Telegram");picker.classList.add("palette");
  pickerBody.append(create("p","Загружаем реакции…","empty"));
  try{
    const data=await api("/api/reactions/"+ref(m));
    if(id!==dialogRun)return;
    const chosen=new Set(data.reactions.filter(r=>r.chosen&&r.key!=="paid").map(r=>r.key));
    const keys=[...new Set([...chosen,...data.options])];
    const grid=create("div",null,"emojiGrid");
    for(const key of keys){
      const b=button("",()=>{picker.close();return setReaction(el,m,key,!chosen.has(key))});
      b.setAttribute("aria-pressed",String(chosen.has(key)));
      b.append(emojiLabel(key));grid.append(b);
    }
    if(data.tags)ui("dialogTitle").textContent="Теги Telegram";
    pickerBody.replaceChildren(keys.length?grid:create("p","Реакции недоступны для этого сообщения","empty"));
    grid.firstChild?.focus();
  }catch(e){if(id===dialogRun){pickerBody.replaceChildren();warn(e)}}
}
async function updateArticle(el,m){
  if(!el.isConnected)return;
  const fresh=await api("/api/updated/"+m.source+"/"+(m.first||m.mid));
  if(!el.isConnected||el.reacting||fresh.source!==m.source||
     (m.parts?fresh.album!==m.album:fresh.mid!==m.mid))return;
  if(m.rateable!==fresh.rateable||m.exportable!==fresh.exportable||
     m.menuStamp!==fresh.menuStamp||m.interactionId!==fresh.interactionId||(m.kind==="messageText"&&
     (m.body!==fresh.body||JSON.stringify(m.entities)!==JSON.stringify(fresh.entities)||
     JSON.stringify(m.link)!==JSON.stringify(fresh.link)))||
     m.keyboard?.revision!==fresh.keyboard?.revision){
    const node=article({...fresh,label:m.label});
    clearPhotos(el);el.replaceWith(node);groupMessages();preload();return;
  }
  // An interaction-only update can hit the metadata deadline. Keep the snapshot
  // for the same message revision until its replacement arrives.
  el.retryRights=!fresh.menu;
  m.menu=fresh.menu??m.menu;m.quick=fresh.quick??m.quick;
  updatePin(el,m,fresh.menu?.pinned??fresh.pinned);
  if(m.interactive&&(el.retryRights||!menuRights(m)||!m.quick))menuLoader.observe(el);
  m.reactions=fresh.reactions;renderInteractions(el,m);
  if(selection){
    for(const node of el.children)if(!node.classList.contains("pickMessage"))node.inert=true;
    syncSelection();
  }
}
setInterval(async()=>{
  if(!chat||!canRead()||checkingChanges)return;
  const id=epoch;checkingChanges=true;
  try{
    const data=await api("/api/changes/"+chat.id+"?after="+revision);
    if(id!==epoch||!data.ids)return;
    if(data.protected!=null&&!!chat.protected!==data.protected||
       data.analyzable!=null&&chat.analyzable!==data.analyzable){
      chat.protected=data.protected;
      chat.analyzable=data.analyzable;
      if(chat.protected){
        endSelection();
        closeMenu();
        for(const btn of posts.querySelectorAll(".forward,.botRow button[title='Скопировать']"))btn.remove();
        ui("saveMedia").hidden=ui("shareMedia").hidden=true;
        ui("saveMedia").removeAttribute("href");
      }
      for(const votes of posts.querySelectorAll(".votes"))votes.hidden=chat.analyzable===false;
      for(const el of posts.querySelectorAll("article[data-mid]")){
        if(!el.message.interactive)continue;
        el.message.menu=null;
        menuLoader.observe(el);
      }
    }
    setKeyboard(data.replyMarkup);
    const ids=new Set(data.ids);
    const affected=[...posts.querySelectorAll("article[data-mid]")].filter(el=>{
      const m=el.message;return m?.interactive&&(m.parts||[m]).some(p=>ids.has(p.mid));
    });
    for(let i=0;i<affected.length&&id===epoch;i+=4){
      await Promise.all(affected.slice(i,i+4).map(el=>updateArticle(el,el.message).catch(()=>{})));
    }
    if(id===epoch)revision=data.revision;
  }catch{}finally{checkingChanges=false}
},6000);
function insertText(value){
  inputText.setRangeText(value,inputText.selectionStart,inputText.selectionEnd,"end");
  inputText.dispatchEvent(new Event("input"));inputText.focus();
}
let emojiList;
ui("insertEmoji").onclick=async()=>{
  if(!sendContext||inputText.readOnly)return;
  const id=dialog("Эмодзи");picker.classList.add("palette");
  const grid=create("div",null,"emojiGrid");
  pickerBody.append(grid);
  const common="😀 😃 😅 😂 🤣 😊 😉 😍 🥰 😇 🤔 🫡 😎 🥳 😢 😭 😡 😱 🙃 🙈 👍 👎 👏 🙌 👋 🤝 👌 🙏 ❤️ 🧡 💙 💚 🔥 ⭐ 🎉 🚀 💯 👀 ✨ ✅".split(" ");
  const shown=new Set();
  const append=values=>{
    for(const value of values){
      if(shown.has(value))continue;
      shown.add(value);
      grid.append(button(value,()=>{
        if(inputText.readOnly||!sendContext)return;
        picker.close();insertText(value);
      }));
    }
  };
  append(common);
  try{
    emojiList??=(await api("/api/emoji")).emoji;
    if(id===dialogRun)append(emojiList||[]);
  }catch{}
};
let replyMarkup=null;
async function setKeyboard(mid){
  if(!chat||mid===replyMarkup)return;
  const id=epoch,box=ui("botKeys"),path="/api/keyboard/"+chat.id;
  replyMarkup=mid;box.replaceChildren();box.hidden=true;
  if(!mid||mid==="0")return;
  try{
    const {keyboard}=await api(path);
    if(id!==epoch||mid!==replyMarkup||!keyboard)return;
    for(const buttons of keyboard.rows){
      const row=create("div",null,"botRow");
      for(const b of buttons){
        const btn=button(b.text,async()=>{
          if(btn.disabled||!sendContext||inputText.readOnly)return;
          btn.disabled=true;
          try{
            const latest=(await api(path)).keyboard;
            if(id!==epoch)return;
            if(latest?.revision!==keyboard.revision){
              box.hidden=true;replyMarkup=null;toast("Клавиатура бота изменилась");return;
            }
            insertText(b.text);
            if(keyboard.once)box.hidden=true;
          }finally{btn.disabled=false}
        });
        if(b.kind!=="draft"){btn.disabled=true;btn.title="Доступно в Telegram"}
        row.append(btn);
      }
      box.append(row);
    }
    box.hidden=false;
  }catch{if(id===epoch)replyMarkup=null}
}
// Folder order is local to this browser. Keep Telegram's order for new folders.
const rail=ui("folders");
const mobileFolders=matchMedia("(max-width:760px)");
let drag=null;
function preference(key,fallback){
  try{return JSON.parse(localStorage.getItem("hub."+key))??fallback}catch{return fallback}
}
function remember(key,value){
  try{localStorage.setItem("hub."+key,JSON.stringify(value));return true}
  catch{toast("Браузер не сохранил настройку");return false}
}
function renderFolders(){
  const names={...directory.folders,active:"На разбор",main:"Все чаты",archive:"Архив"};
  const initial=["active",...(directory.order||["main",...Object.keys(directory.folders)]),"archive"];
  const order=[...new Set([...preference("folders",[]),...initial])].filter(k=>Object.hasOwn(names,k));
  const first=!rail.childElementCount,left=rail.scrollLeft,top=rail.scrollTop;
  if(order.length!==rail.childElementCount||order.some((key,i)=>{
    const b=rail.children[i];
    return b.dataset.folder!==key||b.dataset.name!==names[key];
  })){
    rail.replaceChildren(...order.map(key=>folderButton(key,names[key])));
    rail.scrollTop=top;rail.scrollLeft=left;
  }
  folderCounts(directory.counts);
  for(const b of rail.children){
    const selected=folder===b.dataset.folder;
    b.classList.toggle("selected",selected);
    if(selected)b.setAttribute("aria-current","true");
    else b.removeAttribute("aria-current");
    if(b.dataset.folder==="active")b.title="Каналов на разборе · "+directory.total;
  }
  if(first&&mobileFolders.matches)rail.querySelector(".selected")?.scrollIntoView({inline:"nearest",block:"nearest"});
}
function saveFolders(){
  remember("folders",[...rail.children].map(b=>b.dataset.folder));
}
rail.addEventListener("keydown",e=>{
  const row=e.target.closest("button");
  const keys=mobileFolders.matches?["ArrowLeft","ArrowRight"]:["ArrowUp","ArrowDown"];
  if(!row||!keys.includes(e.key)||e.ctrlKey||e.metaKey||e.shiftKey)return;
  e.preventDefault();
  endDrag(true);
  const prev=e.key===keys[0];
  if(!e.altKey){
    (prev?row.previousElementSibling||rail.lastElementChild:row.nextElementSibling||rail.firstElementChild).focus();
    return;
  }
  if(prev)row.previousElementSibling?.before(row);
  else row.nextElementSibling?.after(row);
  row.focus();row.scrollIntoView({inline:"nearest",block:"nearest"});saveFolders();
});
let ignoreDrop=false;
window.addEventListener("pointerdown",e=>{
  if(drag)endDrag(true);
  else if(e.isPrimary)ignoreDrop=false;
},true);
rail.addEventListener("pointerdown",e=>{
  const row=e.target.closest("button");
  if(!row||e.button||!e.isPrimary)return;
  const horizontal=mobileFolders.matches,touch=e.pointerType==="touch";
  const pos=horizontal?e.clientX:e.clientY;
  const d=drag={row,pointer:e.pointerId,horizontal,touch,x:e.clientX,y:e.clientY,start:pos,pos};
  row.setPointerCapture(d.pointer);
  if(touch)d.timer=setTimeout(beginDrag,450);
});
document.addEventListener("touchstart",e=>{
  if(e.touches.length>1)endDrag(true);
},{capture:true,passive:true});
function movedBeforeHold(point){
  return Math.hypot(point.clientX-drag.x,point.clientY-drag.y)>8;
}
// Touch events can arrive before the corresponding pointer move.
rail.addEventListener("touchmove",e=>{
  if(!drag?.touch)return;
  if(e.touches.length!==1||!e.cancelable)return endDrag(true);
  if(drag.ghost)e.preventDefault();
  else if(movedBeforeHold(e.touches[0]))endDrag(true);
},{passive:false});
function beginDrag(){
  const d=drag;
  if(!d||d.ghost)return;
  if(!d.row.isConnected||d.horizontal!==mobileFolders.matches||!d.row.hasPointerCapture(d.pointer))return endDrag(true);
  // Keep capture on the rail while its children move in the DOM.
  rail.setPointerCapture(d.pointer);
  d.next=d.row.nextElementSibling;
  if(d.touch)d.start=d.pos;
  d.ghost=d.row.cloneNode(true);d.ghost.className="folderGhost";
  d.ghost.disabled=true;d.ghost.setAttribute("aria-hidden","true");
  d.ghost.removeAttribute("data-folder");
  const rect=d.row.getBoundingClientRect();
  Object.assign(d.ghost.style,{left:rect.left+"px",width:rect.width+"px",height:rect.height+"px"});
  document.body.append(d.ghost);
  d.ghost.style.top=rect.top+"px";
  d.row.classList.add("moving");
  d.offset=d.start-rect[d.horizontal?"left":"top"];
  // A touch can start anywhere on the row, including its bottom label.
  d.center=d.touch?rect[d.horizontal?"width":"height"]/2-d.offset:0;
}
function moveFolder(){
  const d=drag;
  const edge=d.horizontal?"left":"top",size=d.horizontal?"width":"height";
  const scroll=d.horizontal?"scrollLeft":"scrollTop";
  d.ghost.style[edge]=d.pos-d.offset+"px";
  const area=rail.getBoundingClientRect();
  if(Math.abs(d.pos-d.start)>6){
    if(d.pos<area[edge]+35)rail[scroll]-=9;
    else if(d.pos>area[edge]+area[size]-35)rail[scroll]+=9;
  }
  placeFolder(d);
  d.frame=requestAnimationFrame(moveFolder);
}
function placeFolder(d){
  const edge=d.horizontal?"left":"top",size=d.horizontal?"width":"height";
  const before=[...rail.children].find(row=>{
    if(row===d.row)return false;
    const r=(d.horizontal||d.touch?row:row.firstElementChild).getBoundingClientRect();
    return d.pos+d.center<r[edge]+r[size]/2;
  });
  if(d.row.nextElementSibling!==(before||null))rail.insertBefore(d.row,before||null);
  d.placedAt=d.pos;
}
rail.addEventListener("pointermove",e=>{
  if(!drag||drag.pointer!==e.pointerId)return;
  drag.pos=drag.horizontal?e.clientX:e.clientY;
  if(!drag.ghost&&drag.touch){
    if(movedBeforeHold(e))endDrag(true);
    return;
  }
  if(drag.frame||Math.abs(drag.pos-drag.start)<=6)return;
  if(!drag.ghost)beginDrag();
  if(drag?.ghost)moveFolder();
});
function endDrag(cancel){
  const d=drag;if(!d)return;
  drag=null;clearTimeout(d.timer);
  ignoreDrop=cancel||!!d.ghost;
  if(!d.ghost)return;
  cancelAnimationFrame(d.frame);d.ghost.remove();d.row.classList.remove("moving");
  if(!cancel&&d.frame&&d.pos!==d.placedAt)placeFolder(d);
  if(d.row.nextElementSibling===d.next)return;
  if(cancel)rail.insertBefore(d.row,d.next);
  else saveFolders();
}
window.addEventListener("pointerup",e=>{
  if(drag?.pointer!==e.pointerId)return;
  const pos=drag.horizontal?e.clientX:e.clientY;
  if(Number.isFinite(pos))drag.pos=pos;
  endDrag(drag.horizontal!==mobileFolders.matches);
},true);
window.addEventListener("pointercancel",e=>{if(drag?.pointer===e.pointerId)endDrag(true)},true);
rail.addEventListener("lostpointercapture",e=>{
  if(drag?.pointer===e.pointerId&&e.target===(drag.ghost?rail:drag.row))endDrag(true);
});
window.addEventListener("blur",()=>endDrag(true));
document.addEventListener("visibilitychange",()=>{if(document.hidden)endDrag(true)});
mobileFolders.addEventListener("change",()=>{
  endDrag(true);
  rail.querySelector(".selected")?.scrollIntoView({inline:"nearest",block:"nearest"});
});
document.addEventListener("keydown",e=>{if(e.key==="Escape")endDrag(true)});
rail.addEventListener("click",e=>{if(ignoreDrop&&e.detail){e.preventDefault();e.stopPropagation()}},true);
rail.oncontextmenu=e=>{if(drag)e.preventDefault()};
const themes={mist:"Дымка",day:"День",night:"Ночь",glass:"Liquid Glass"};
const papers={plain:"Без узора",coast:"Прибой",lilac:"Сирень",dawn:"Рассвет",sky:"Сумерки"};
let theme=preference("theme","mist"),wallRun=0,wallURL;
if(!Object.hasOwn(themes,theme))theme="mist";
document.documentElement.dataset.theme=theme;
function paperOf(cid){
  return preference("wall."+cid,"default");
}
function localImage(cid,file){
  return new Promise((resolve,reject)=>{
    const open=indexedDB.open("hub.wallpapers",1);
    open.onupgradeneeded=()=>open.result.createObjectStore("images");
    open.onerror=()=>reject(open.error);
    open.onsuccess=()=>{
      const db=open.result,tx=db.transaction("images",file===undefined?"readonly":"readwrite");
      const store=tx.objectStore("images");
      const req=file===undefined?store.get(cid):file?store.put(file,cid):store.delete(cid);
      tx.oncomplete=()=>{db.close();resolve(req.result)};
      tx.onabort=()=>{db.close();reject(tx.error)};
    };
  });
}
async function applyWallpaper(){
  const id=++wallRun;
  if(wallURL)URL.revokeObjectURL(wallURL);
  historyPanel.style.backgroundImage="";historyPanel.dataset.paper="default";
  if(!chat||news)return;
  const key=paperOf(chat.id);
  if(Object.hasOwn(papers,key))historyPanel.dataset.paper=key;
  if(key!=="file")return;
  try{
    const file=await localImage(chat.id);
    if(id!==wallRun||!file)return;
    wallURL=URL.createObjectURL(file);historyPanel.dataset.paper="file";
    historyPanel.style.backgroundImage='url("'+wallURL+'")';
  }catch{if(id===wallRun)toast("Не удалось открыть фон")}
}
function money(n){
  return n>0&&n<.0001?"< 0,0001 $":n.toLocaleString("ru-RU",{
    style:"currency",currency:"USD",currencyDisplay:"narrowSymbol",minimumFractionDigits:2,maximumFractionDigits:4
  });
}
async function showBudget(){
  const id=dialog("Лимит OpenAI",()=>{
    ui("appearance").click();
    ui("openBudget").focus();
  });
  const current=()=>id===dialogRun&&picker.open;
  const url="/api/settings/budget";
  const box=create("div",null,"budgetBody");
  pickerBody.append(box);
  function issue(text){
    ui("problem").textContent=text;
    box.append(button("Обновить данные",showBudget,"budgetReload"));
  }
  function render(data,saved=false){
    if(!current())return;
    const [year,month]=data.month.split("-").map(Number);
    const period=new Date(year,month-1,1).toLocaleString("ru-RU",{month:"long",year:"numeric"});
    const reset=new Date(year,month,1).toLocaleString("ru-RU",{day:"numeric",month:"long"});
    const limit=data.cents/100,used=data.spent+data.reserved;
    const head=create("div",null,"budgetLine");
    const refresh=button("Обновить",showBudget,"budgetReload");
    head.append(create("b","Лента · "+period),refresh);
    const balance=create("div",money(data.remaining),"budgetBalance");
    const meter=create("progress");
    meter.max=limit||1;meter.value=Math.min(used,limit);
    meter.setAttribute("aria-label","Использовано с учётом резерва");
    const line=(label,value)=>{
      const row=create("div",null,"budgetLine");
      row.append(create("span",label),create("b",money(value)));return row;
    };
    box.replaceChildren(head,create("small","Осталось из "+money(limit)),balance,meter,
      line("Потрачено",data.spent),line("В резерве",data.reserved));
    if(data.reserved)box.append(create("small","Резерв покрывает запросы без окончательной суммы."));
    box.append(create("small","Счётчик обнулится "+reset+" в 00:00 UTC. Лимит сохранится."));
    const form=create("form");
    const label=create("label","Лимит в месяц, USD");label.htmlFor="budgetAmount";
    const input=create("input");input.id=label.htmlFor;input.inputMode="decimal";
    input.autocomplete="off";input.value=String(limit).replace(".",",");
    input.setAttribute("aria-describedby","budgetHint");
    const hint=create("small");hint.id="budgetHint";
    const note=create("div",saved?"Лимит сохранён на всех устройствах.":"");
    if(saved)box.scrollTop=0;
    note.setAttribute("role","status");
    const save=create("button","Сохранить","primary");save.type="submit";
    let cents=null,writing=false,confirmed=false;
    function validate(){
      const raw=input.value.trim().replace(",",".");
      cents=/^\d{1,4}(?:\.\d{1,2})?$/.test(raw)?Math.round(Number(raw)*100):null;
      input.setAttribute("aria-invalid",String(cents===null));
      save.disabled=cents===null||cents===data.cents;
      refresh.disabled=cents!==data.cents;
      hint.textContent=cents===null?"Введи сумму от 0 до 9 999,99 с точностью до цента.":
        cents===0?"Новые платные запросы будут приостановлены. Начатые могут завершиться.":
        cents/100<=used?"Сумма уже израсходована или зарезервирована. Новые запросы будут ждать.":
        "Лимит действует только для этой ленты. Укажи 0, чтобы приостановить платные запросы.";
      save.textContent=cents!==null&&cents>data.cents?"Повысить до "+money(cents/100):"Сохранить";
    }
    input.oninput=()=>{note.textContent="";validate()};
    validate();
    form.append(label,input,hint,save,note);
    box.append(form);
    form.onsubmit=async e=>{
      e.preventDefault();
      if(writing||save.disabled||!current())return;
      if(cents>data.cents&&!confirmed){
        input.disabled=save.disabled=true;
        const cancel=button("Отмена",()=>{
          input.disabled=save.disabled=false;note.replaceChildren();input.focus();
        },"budgetReload");
        const confirm=button("Подтвердить повышение",()=>{
          if(!current()||writing)return;
          confirmed=true;note.replaceChildren();save.disabled=false;form.requestSubmit();
        },"primary");
        note.replaceChildren(create("div","Повысить лимит с "+money(limit)+" до "+money(cents/100)+" в месяц?"),cancel,confirm);
        cancel.focus();return;
      }
      writing=true;refresh.disabled=save.disabled=input.disabled=true;save.textContent="Сохраняем…";
      try{
        const result=await api(url,{cents,revision:data.revision});
        if(!current()){toast("Лимит OpenAI сохранён");return}
        render(result,true);
        if(current())ui("close").focus();
      }catch(e){
        if(e.status===401)return error(e);
        if(!current()){toast("Проверь лимит OpenAI в настройках");return}
        save.textContent="Сохранить";
        issue(e.status===409?"Лимит мог измениться на другом устройстве. Обнови данные.":
          "Не удалось подтвердить сохранение. Обнови данные перед повтором.");
      }
    };
  }
  box.append(create("p","Загружаем расходы…"));
  try{render(await api(url))}
  catch(e){
    if(!current())return;
    if(e.status===401)return error(e);
    box.replaceChildren();issue("Не удалось загрузить расходы.");
  }
}
const categorizationURL="/api/settings/categorization";
let rollbackPending=null;
function categorizationDate(value){
  return new Date(value*1000).toLocaleString("ru-RU",{
    day:"numeric",month:"short",year:"numeric",hour:"2-digit",minute:"2-digit"
  });
}
function renderEvaluation(host,entry){
  if(!entry.candidate)return;
  host.append(create("h4","Синтетическая контрольная выборка"),
    create("small","Версия набора"),create("p",entry.controls,"version"));
  if(entry.scores===null){
    host.append(create("p","Метрики прежнего контрольного набора недоступны."));
    return;
  }
  for(const [key,title] of [["sol","Sol · текст"],["luna","Luna · изображение и подпись"]]){
    const scores=entry.scores?.[key];
    if(!scores)continue;
    host.append(create("h4",title));
    statRow(host,"Примеров",scores.total);
    statRow(host,"Полных пар",scores.paired);
    if(scores.paired){
      const before=scores.correct+scores.regressed,after=scores.correct+scores.fixed;
      statRow(host,"Верных ответов до → после",before+" → "+after);
    }
    statRow(host,"Исправлено ошибок",scores.fixed);
    statRow(host,"Из них по нужной теме",scores.targetFixed);
    statRow(host,"Новых ошибок",scores.regressed);
    statRow(host,"Оба ответа верны",scores.correct);
    statRow(host,"Оба ответа ошибочны",scores.wrong);
    statRow(host,"Пропуски",scores.missing);
    statRow(host,"Отказы",scores.refused);
    statRow(host,"Неопределённые ответы",scores.uncertain);
    statRow(host,"Разные модели или версии",scores.mismatch);
  }
}
function renderCategorization(box,data,actions){
  const states={waiting:"Ожидание",offline:"Нет связи",analyzing:"Анализ исправлений",checking:"Идёт проверка",
    applied:"Правило добавлено",rejected:"Правило отклонено",rolled_back:"Откат",expired:"Проверка устарела"};
  const reasons={
    offline:"Категоризация недоступна. Проверь подключение и обнови данные.",
    scan:"Ждём проверки доступа к каналам и актуальности исправлений в Telegram.",
    waiting:"Ждём новых независимых исправлений.",rule_limit:"Достигнут предел числа правил.",
    owner:"Откат по запросу владельца.",baseline_changed:"Изменилась исходная версия.",
    stale:"Данные для проверки устарели.",unsupported:"Недостаточно примеров для правила.",
    no_coverage:"В контрольном наборе нет подходящей пары примеров для проверки правила.",
    boundary:"Модель ошиблась на целевом примере или контрпримере.",
    duplicate:"Такое правило уже есть.",length:"Превышена длина инструкции.",
    incomplete:"Не для всех примеров удалось сравнить оба ответа.",regression:"Появились новые ошибки.",
    no_gain:"Правило не исправило целевую ошибку.",improved:"Целевая ошибка исправлена.",
    unconfirmed:"Результат запроса не подтверждён.",refusal:"Модель отказалась отвечать.",
    paused:"Обработка приостановлена.",rate_check:"Расход превысил резерв. Нужна проверка тарифов.",
    budget:"Лимита ленты не хватает на запрос.",improvement_budget:"Лимита на улучшение правил не хватает на запрос.",
    cooldown:"Ждём повторной попытки после ограничения частоты запросов.",
    revoked:"Условия для отправки запроса изменились.",cancelled:"Запрос отменён."
  };
  function reasonText({state,reason}){
    if(reason==="duplicate"&&(state==="analyzing"||state==="checking"))return "Такой запрос уже зарегистрирован.";
    return Object.hasOwn(reasons,reason)?reasons[reason]:"Причина неизвестна.";
  }
  const head=create("div",null,"budgetLine");
  head.append(create("b",states[data.state]||"Состояние неизвестно"),button("Обновить",showCategorization,"budgetReload"));
  box.append(head);
  if(data.reason)box.append(create("p",reasonText(data)));
  statRow(box,"Решений за 30 дней",data.totalDecisions??"—");
  statRow(box,"Активных проверенных решений",data.decisions);
  if(data.state!=="offline"&&data.nextScan)statRow(box,"Следующая проверка",categorizationDate(data.nextScan));
  const {analysis,evaluation,limit}=data.budget;
  const reserved=analysis.reserved+evaluation.reserved;
  statRow(box,"Расход за месяц UTC",money(analysis.spent+evaluation.spent));
  const costs=create("details");
  costs.append(create("summary","Расходы на улучшение правил"));
  statRow(costs,"Анализ · "+analysis.calls+" зап.",money(analysis.spent));
  statRow(costs,"Проверка · "+evaluation.calls+" зап.",money(evaluation.spent));
  statRow(costs,"Лимит на месяц",money(limit));
  statRow(costs,"В резерве",money(reserved));
  box.append(costs);
  if(data.state!=="offline"){
    box.append(create("h3","Активная версия"),create("p",data.activeVersion,"version"),
      create("h3","Правила"));
    for(const rule of data.rules)box.append(create("p",rule,"version"));
    if(!data.rules.length)box.append(create("p","Действуют базовые правила."));
    box.append(actions,create("h3","По исправленным постам"));
    if(data.errors.length)box.append(create("small","Частые ошибки · исходная тема → выбранная"));
    for(const row of data.errors){
      statRow(box,topicName(row.before)+" → "+topicName(row.after),row.count);
    }
    if(!data.errors.length)box.append(create("p","Пока нет повторяющихся ошибок."));
  }
  box.append(create("h3","История"));
  if(!data.history.length)box.append(create("p","Проверок ещё не было."));
  for(const entry of data.history){
    const item=create("details");
    item.append(create("summary",categorizationDate(entry.created)+" · "+(states[entry.state]||"Состояние неизвестно")));
    if(entry.reason)item.append(create("p",reasonText(entry)));
    if(entry.completed)statRow(item,"Завершено",categorizationDate(entry.completed));
    statRow(item,"Запросов",entry.calls);
    statRow(item,"Расход",money(entry.spent));
    statRow(item,"В резерве",entry.reserved==null?"—":money(entry.reserved));
    statRow(item,"Суммарное время запросов",entry.elapsed.toLocaleString("ru-RU",{maximumFractionDigits:2})+" с");
    item.append(create("h4","Исправленные посты"),
      create("p",topicName(entry.before)+" → "+topicName(entry.after)));
    statRow(item,"Примеров для анализа",entry.examples);
    if(entry.rule)item.append(create("p",entry.rule,"version"));
    item.append(create("small","Исходная версия"),create("p",entry.baseline,"version"));
    if(entry.candidate)item.append(create("small","Версия с новым правилом"),create("p",entry.candidate,"version"));
    renderEvaluation(item,entry);
    box.append(item);
  }
}
async function showCategorization(){
  const id=dialog("Категоризация",()=>{
    ui("appearance").click();
    ui("openCategorization").focus();
  });
  const current=()=>id===dialogRun&&picker.open;
  const box=create("div",null,"pilotBody categorization");
  const note=create("div","Загружаем данные…");
  note.setAttribute("role","status");
  pickerBody.append(box);
  box.append(note);
  function issue(e,writing){
    if(e.status===401)return error(e);
    if(!current()){
      if(writing)toast("Проверь активную версию в настройках");
      return;
    }
    note.textContent=e.detail==="not linked"?"Telegram недоступен. Проверь подключение.":
      writing&&e.status===409?"Версия изменилась. Обнови данные перед откатом.":
      writing?"Не удалось подтвердить откат. Обнови данные и проверь активную версию.":
      e.status===503?"Категоризация временно недоступна.":"Не удалось загрузить данные.";
    const retry=button("Обновить данные",showCategorization,"budgetReload");
    box.replaceChildren(note,retry);
    retry.focus();
  }
  function render(data,saved=false){
    if(!current()){
      if(saved)toast("Откат выполнен");
      return;
    }
    note.textContent=saved?"Откат выполнен.":"";
    box.replaceChildren(note);
    const actions=create("div");
    renderCategorization(box,data,actions);
    if(data.rollbackAllowed===true&&data.rollbackVersion){
      const undo=button("Откатить последнее правило",()=>{
        const cancel=button("Отмена",()=>{
          actions.replaceChildren(undo);
          undo.focus();
        },"budgetReload");
        const confirm=button("Подтвердить откат",async()=>{
          if(!current()||rollbackPending)return;
          cancel.disabled=confirm.disabled=true;
          confirm.textContent="Выполняем откат…";
          rollbackPending=api(categorizationURL+"/rollback",{expectedVersion:data.activeVersion});
          try{render(await rollbackPending,true)}
          catch(e){issue(e,true)}
          finally{rollbackPending=null}
        },"primary");
        actions.replaceChildren(create("h3","Откатить последнее правило?"),
          create("small","Активная версия"),create("p",data.activeVersion,"version"),
          create("small","После отката"),create("p",data.rollbackVersion,"version"),
          cancel,confirm);
        cancel.focus();
      },"rollback");
      actions.append(undo);
    }
    if(saved){box.scrollTop=0;ui("close").focus()}
  }
  try{
    if(rollbackPending)await rollbackPending.catch(()=>{});
    if(current())render(await api(categorizationURL));
  }catch(e){issue(e,false)}
}
ui("appearance").onclick=()=>{
  const run=dialog("Настройки"),wrap=create("div",null,"appearanceBody");
  pickerBody.append(wrap);
  for(const [id,title,open] of [["openBudget","Лимит OpenAI",showBudget],
    ["openCategorization","Категоризация",showCategorization],
    ["openSourceHealth","Доступность каналов",showSourceHealth]]){
    const link=button(title,open,"prefLink settingsLink");
    link.id=id;link.append(create("span","›"));
    wrap.append(link);
  }
  if(!news||feedMode!=="review"){
    const hints=button(hideHints?"Показать отметки подборки":"Скрыть отметки подборки",()=>{
      hideHints=!hideHints;remember("hideFeedHints",hideHints);
      picker.close();
      if(news)return switchView(true,true);
    },"prefLink settingsLink");
    wrap.append(hints);
  }
  if(portal.enabled||canEnroll)portal.settings(wrap);
  const choices=create("div",null,"themes");
  wrap.append(create("b","Тема приложения"),choices);
  function mark(parent,key){
    for(const btn of parent.children)btn.setAttribute("aria-pressed",String(btn.dataset.key===key));
  }
  for(const [key,label] of Object.entries(themes)){
    const b=button("",()=>{
      theme=key;remember("theme",key);document.documentElement.dataset.theme=key;
      mark(choices,key);applyWallpaper();
    });
    b.dataset.key=key;
    const sample=create("span",null,"sample");
    sample.append(create("i"),create("i"));b.append(sample,label);choices.append(b);
  }
  mark(choices,theme);
  if(chat&&!news){
    const cid=chat.id,swatches=create("div",null,"swatches");
    wrap.append(create("b","Фон · "+chatName(chat)),swatches);
    for(const [key,label] of Object.entries({default:"По теме",...papers})){
      const b=button("",()=>{
        if(paperOf(cid)==="file")localImage(cid,null).catch(()=>{});
        remember("wall."+cid,key);mark(swatches,key);applyWallpaper();
        upload.textContent="Выбрать изображение…";
      });
      b.dataset.key=key;
      const sw=create("span");sw.dataset.paper=key;
      b.append(sw,label);swatches.append(b);
    }
    mark(swatches,paperOf(cid));
    const file=create("input");file.type="file";file.hidden=true;file.accept="image/jpeg,image/png,image/webp";
    const upload=button(paperOf(cid)==="file"?"Заменить изображение…":"Выбрать изображение…",()=>file.click(),"prefLink");
    file.onchange=async()=>{
      const image=file.files[0];if(!image)return;
      try{
        if(!["image/jpeg","image/png","image/webp"].includes(image.type)||image.size>8*1024**2)throw Error();
        const bitmap=await createImageBitmap(image);bitmap.close();
        if(dialogRun!==run||!picker.open)return;
        await localImage(cid,image);remember("wall."+cid,"file");
        mark(swatches,"file");applyWallpaper();upload.textContent="Заменить изображение…";
        ui("problem").textContent="";
      }catch{ui("problem").textContent="Выбери JPG, PNG или WebP до 8 МБ и проверь доступ к памяти браузера."}
    };
    wrap.append(file,upload);
  }else wrap.append(create("small","Открой чат или канал, чтобы выбрать для него фон."));
  wrap.append(create("b","Папки"),create("small","Перетащи значок папки или используй Alt + ↑ / ↓."),
    button("Вернуть порядок Telegram",()=>{remember("folders",[]);renderFolders();picker.close()},"prefLink"),
    create("small","Оформление и порядок папок сохраняются только в этом браузере."));
};
const contextBox=ui("context"),menu=ui("menu");
let contextRun=0;
const menuIcons={
  read:"M2 12l5 5L17 6 M10 14l3 3L23 6",
  reply:"M19 19Q19 9 10 9V4L2 12l8 8v-5q6 0 9 4Z",
  copy:"M9 9h12v12H9z M15 6V3H3v12h3",
  link:"M10 13a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-2 2 M14 11a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l2-2",
  pin:"M15 3l6 6-4 1-4 5-1 5-8-8 5-1 5-4z M8 16l-6 6",
  forward:"M3 19Q3 9 14 9V4l8 8-8 8v-5q-7 0-11 4Z",
  select:"M21 11v7q0 3-3 3H6q-3 0-3-3V6q0-3 3-3h10 M8 11l4 4L22 4",
  delete:"M3 6h18 M9 6V3h6v3 M5 6l1 15h12l1-15 M10 10v7 M14 10v7"
};
function updatePin(el,m,pinned){
  if(pinned==null)return;
  m.pinned=pinned;
  if(m.menu)m.menu.pinned=pinned;
  const by=el.querySelector(".by");
  if(!pinned)by.querySelector(".pinMark")?.remove();
  else if(!by.querySelector(".pinMark")){
    const mark=create("span",null,"pinMark");mark.title="Закреплено";
    mark.setAttribute("aria-label",mark.title);mark.setAttribute("role","img");
    mark.innerHTML='<svg viewBox="0 0 24 24"><path d="'+menuIcons.pin+'"/></svg>';
    by.insertBefore(mark,by.querySelector("time"));
  }
}
function menuRights(m){
  if(m.menuStamp&&m.menu?.stamp===m.menuStamp&&
     m.menu.ids?.join()===(m.parts||[m]).map(p=>p.mid).join())return m.menu;
}
async function refreshRights(el){
  const m=el.message,id=epoch,tid=topic?.id||0;
  const data=await api("/api/menu/"+m.source+"/"+(m.first||m.mid)+"?topic="+tid+"&known="+m.menuStamp);
  if(!el.isConnected||id!==epoch||chat?.id!==m.source||(topic?.id||0)!==tid)return;
  if(data.changed){
    clearPhotos(el);el.replaceWith(article({...data.changed,label:m.label}));groupMessages();preload();return;
  }
  m.menu=data;
  el.retryRights=false;
  if(menuRights(m))updatePin(el,m,data.pinned);
  if(selection)syncSelection();
  return menuRights(m);
}
// Only a partial page (timeout, album merge or failed TDLib lookup) needs a retry.
// Keep it outside openMenu so an open menu never shifts under the pointer.
function loadMenu(el){
  if(el.loadingMenu)return el.loadingMenu;
  const m=el.message,id=epoch,tid=topic?.id||0;
  const current=()=>el.isConnected&&id===epoch&&!news&&chat?.id===m.source&&(topic?.id||0)===tid;
  if(!current())return;
  const jobs=[];
  if(el.retryRights||!menuRights(m))jobs.push(refreshRights(el));
  if(!m.quick)jobs.push(api("/api/reactions/"+ref(m)).then(data=>{
    if(current())m.quick=data.options?.slice(0,6);
  }));
  el.loadingMenu=Promise.allSettled(jobs).finally(()=>{delete el.loadingMenu});
  return el.loadingMenu;
}
const menuQueue=new Set();
let menuRequests=0;
function drainMenus(){
  while(menuRequests<2&&menuQueue.size){
    const el=menuQueue.values().next().value;
    menuQueue.delete(el);
    if(!el.isConnected)continue;
    menuLoader.unobserve(el);
    menuRequests++;
    Promise.resolve(loadMenu(el)).finally(()=>{menuRequests--;drainMenus()});
  }
}
const menuLoader=new IntersectionObserver(entries=>{
  for(const {target,isIntersecting} of entries){
    if(isIntersecting)menuQueue.add(target);else menuQueue.delete(target);
  }
  drainMenus();
},{root:sc,rootMargin:"300px"});
let hold=null;
function cancelHold(){
  clearTimeout(hold?.timer);hold=null;
}
function consumeRelease(e){
  // A long touch can synthesize a click on the newly opened dialog or one of its actions.
  if(e.cancelable)e.preventDefault();
}
function showHeldMessage(){
  if(!hold||hold.opened)return;
  const {el,x,y}=hold;
  if(!el.isConnected||selection||(!el.chat&&!canRead()))return cancelHold();
  hold.opened=true;
  document.addEventListener("touchend",consumeRelease,{capture:true,passive:false,once:true});
  if(el.chat)return openChatMenu(el,{clientX:x,clientY:y});
  openMenu(el,el.message,el,{clientX:x,clientY:y});
}
document.addEventListener("pointerdown",e=>{
  document.removeEventListener("touchend",consumeRelease,true);
  cancelHold();
  if(e.pointerType!=="touch"||!e.isPrimary||selection)return;
  const el=e.target.closest("#chats button[data-cid],#posts .bubble[aria-haspopup]");
  if(!el||(!el.chat&&(!canRead()||e.target.closest("a,button,input,textarea"))))return;
  hold={el,x:e.clientX,y:e.clientY,id:e.pointerId,timer:setTimeout(showHeldMessage,450)};
},true);
document.addEventListener("pointermove",e=>{
  if(hold?.id===e.pointerId&&Math.hypot(e.clientX-hold.x,e.clientY-hold.y)>10)cancelHold();
},true);
for(const type of ["pointerup","pointercancel"]){
  document.addEventListener(type,e=>{if(hold?.id===e.pointerId)cancelHold()},true);
}
sc.addEventListener("scroll",cancelHold,{passive:true});
chatList.addEventListener("scroll",cancelHold,{passive:true});
window.addEventListener("blur",cancelHold);
document.addEventListener("visibilitychange",cancelHold);
function messageControls(el,by,m,bubble){
  updatePin(el,m,menuRights(m)?.pinned??m.pinned);
  const trigger=bubble?el:button("",()=>openMenu(el,m,trigger),"messageMenu");
  trigger.setAttribute("aria-haspopup","menu");
  if(bubble){
    el.tabIndex=0;
    el.setAttribute("aria-keyshortcuts","Shift+F10");
    el.setAttribute("aria-description","Действия с сообщением — Shift+F10 или удержание.");
    el.ondblclick=async e=>{
      if(selection||e.button||e.ctrlKey||e.altKey||e.metaKey||e.shiftKey||!canRead()||
         !sendContext||composer.hidden||sendContext.draft.busy||
         e.target.closest("a,button,input,textarea,video,audio,[role=button]"))return;
      const intent=++replyIntent;
      const rights=menuRights(m)||await refreshRights(el).catch(()=>null);
      if(intent!==replyIntent||!rights?.reply||!el.isConnected||selection||!canRead())return;
      window.getSelection()?.removeAllRanges();
      chooseReply(m);
    };
  }else{
    trigger.title="Действия с сообщением";trigger.setAttribute("aria-label",trigger.title);
    trigger.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>';
    by.append(trigger);
  }
  if(!posts.inert&&(!menuRights(m)||!m.quick))menuLoader.observe(el);
  el.oncontextmenu=e=>{
    if(e.shiftKey||e.target.closest("a,input,textarea")||(!bubble&&e.target.closest("video,audio")))return;
    e.preventDefault();
    if(selection)return;
    if(hold?.el===el){showHeldMessage();return}
    if(bubble&&e.pointerType==="touch")return;
    openMenu(el,m,trigger,e.clientX||e.clientY?e:null);
  };
  el.onkeydown=e=>{
    if(!selection&&(e.key==="ContextMenu"||(e.shiftKey&&e.key==="F10"))){
      e.preventDefault();openMenu(el,m,trigger);
    }
  };
}
function closeMenu(){
  contextRun++;
  if(contextBox.open)contextBox.close();
}
contextBox.onclose=()=>{
  if(contextBox.open)return;
  posts.querySelector(".menuTarget")?.classList.remove("menuTarget");
  menu.replaceChildren();schedule();
};
contextBox.onclick=e=>{if(e.target===contextBox)closeMenu()};
contextBox.onkeydown=e=>{
  const list=[...menu.querySelectorAll("button:not([disabled])")],i=list.indexOf(document.activeElement);
  if(!list.length)return;
  const index={ArrowDown:i+1,ArrowRight:i+1,ArrowUp:i-1,ArrowLeft:i-1,Home:0,End:list.length-1}[e.key];
  if(typeof index==="number"){e.preventDefault();list[(index+list.length)%list.length].focus()}
};
async function copyValue(value){
  try{await navigator.clipboard.writeText(value);toast("Скопировано")}
  catch{dialog("Скопировать");const box=create("textarea");box.readOnly=true;box.value=value;pickerBody.append(box);box.select()}
}
function confirmMenu(el,m,rights,remove){
  const id=dialog(remove?"Удалить сообщение?":rights.pinned?"Открепить сообщение?":"Закрепить сообщение?");
  const text=m.body?.slice(0,120)||"Вложение";
  pickerBody.append(create("p",chatName(chat)+" · "+text,"actionSummary"));
  if(m.parts)pickerBody.append(create("small",remove?"Будет удалён весь альбом · "+m.parts.length:"Закрепляется первое сообщение альбома.","actionSummary"));
  if(remove)pickerBody.append(create("small","Отменить удаление нельзя.","actionSummary"));
  const consent=create("input");consent.type="checkbox";
  if(remove&&rights.paid){
    const label=create("label",null,"actionSummary");
    label.append(consent," Это оплаченный пост. При досрочном удалении Telegram может вернуть оплату заказчику. Подтверждаю удаление.");
    pickerBody.append(label);
    consent.onchange=()=>pickerBody.querySelectorAll(".dangerOption").forEach(b=>b.disabled=!consent.checked);
  }
  const topicId=topic?.id||0;
  function option(label,action){
    const b=button(label,async()=>{
      if(!el.isConnected||id!==dialogRun)return;
      const buttons=pickerBody.querySelectorAll("button");
      buttons.forEach(x=>x.disabled=true);
      try{
        consent.disabled=true;
        await api("/api/menu/"+m.source+"/"+(m.first||m.mid),{topic:topicId,stamp:m.menuStamp,action,refund_warning_accepted:consent.checked});
        if(el.isConnected){
          if(remove){
            if(sendContext?.draft.reply?.mid===(m.first||m.mid))chooseReply(null);
            clearPhotos(el);el.remove();
            groupMessages();
            if(!posts.querySelector("article"))empty("Нет сообщений.");
          }else updatePin(el,m,!rights.pinned);
        }
        if(dialogRun===id)picker.close();
        toast(remove?"Сообщение удалено":rights.pinned?"Сообщение откреплено":"Сообщение закреплено");
      }catch(e){
        if(id===dialogRun)ui("problem").textContent=e.status===409?e.message:"Нет подтверждения Telegram. Проверь состояние сообщения.";
      }
    },remove?"dangerOption":"pinOption");
    if(remove&&rights.paid)b.disabled=true;
    pickerBody.append(b);
  }
  if(remove){
    if(rights.self)option("Удалить у меня","deleteSelf");
    if(rights.everyone)option("Удалить у всех","deleteAll");
  }else if(rights.pinned)option("Открепить","unpin");
  else{
    if(rights.private)option("Закрепить у меня","pinSelf");
    option(rights.private?"Закрепить для обоих":"Закрепить без уведомления","pin");
  }
  pickerBody.append(button("Отмена",()=>picker.close(),"cancelOption"));
}
function showContext(trigger,event,label){
  const point=trigger.getBoundingClientRect();
  const x=event?.clientX??point.left,y=event?.clientY??point.bottom;
  for(const node of [contextBox,menu])node.setAttribute("aria-label",label);
  if(event)trigger.focus({preventScroll:true});
  contextBox.showModal();
  const rect=contextBox.getBoundingClientRect();
  contextBox.style.left=Math.max(8,Math.min(x,innerWidth-rect.width-8))+"px";
  contextBox.style.top=Math.max(8,Math.min(y,innerHeight-rect.height-8))+"px";
  pauseVideos();
}
function openChatMenu(b,event){
  cancelRowTap();
  if(news||!b.isConnected||contextBox.open||picker.open||viewer.open)return;
  const c=b.chat,run=++contextRun;
  const actions=create("div",null,"menuItems");
  const item=button("",()=>{
    const live=contextBox.open&&run===contextRun&&b.isConnected&&b.chat.id===c.id&&!news;
    closeMenu();
    if(live)return readDialog(c);
  },"menuItem read");
  item.setAttribute("role","menuitem");
  item.innerHTML='<svg aria-hidden="true" viewBox="0 0 24 24"><path d="'+menuIcons.read+'"/></svg>';
  item.append(c.forum?"Прочитать все темы":"Прочитать всё");
  item.disabled=readingAll.has(c.id);
  actions.append(item);
  menu.replaceChildren(create("div",chatName(c),"menuSource"),actions);
  showContext(b,event,"Действия с чатом");
}
function openMenu(el,m,trigger,event){
  if(!el.isConnected||news||chat?.id!==m.source||picker.open||contextBox.open)return;
  const run=++contextRun,tid=topic?.id||0;
  const live=()=>contextBox.open&&run===contextRun&&el.isConnected&&chat?.id===m.source&&(topic?.id||0)===tid;
  const reactions=create("div",null,"quickReactions"),actions=create("div",null,"menuItems");
  menu.replaceChildren(reactions,actions);
  function row(key,label,fn){
    const b=button("",()=>{const ok=live();closeMenu();if(ok)return fn()},"menuItem "+key);
    b.setAttribute("role","menuitem");
    b.innerHTML='<svg aria-hidden="true" viewBox="0 0 24 24"><path d="'+menuIcons[key]+'"/></svg>';
    b.append(label);actions.append(b);
  }
  const rights=menuRights(m);
  if(!composer.hidden&&sendContext&&rights?.reply)row("reply","Ответить",()=>chooseReply(m));
  if(m.body&&rights?.copy&&canExport(m))row("copy","Копировать текст",async()=>{
    const now=await refreshRights(el);
    if(now?.copy&&canExport(m))return copyValue(m.body);
    if(run+1===contextRun)toast("Текст изменился или копирование недоступно.");
  });
  if(rights?.link&&canExport(m))row("link","Копировать ссылку",()=>copyValue(rights.link));
  if(rights?.pin)row("pin",rights.pinned?"Открепить":"Закрепить",()=>confirmMenu(el,m,rights,false));
  if(rights?.forward&&canExport(m)){
    row("forward","Переслать",()=>forwardFrom(m));
    row("select","Выделить",()=>chat.channel?forwardFrom(m,false,true):startSelection(el));
  }
  if(rights?.self||rights?.everyone)row("delete","Удалить",()=>confirmMenu(el,m,rights,true));
  const chosen=new Set((m.reactions||[]).filter(r=>r.chosen&&r.key!=="paid").map(r=>r.key));
  const keys=[...new Set([...chosen,...(m.quick||[])])];
  for(const key of keys.slice(0,5)){
    const b=button("",()=>{const ok=live();closeMenu();if(ok)return setReaction(el,m,key,!chosen.has(key))});
    b.append(emojiLabel(key));b.setAttribute("role","menuitemcheckbox");
    b.setAttribute("aria-checked",String(chosen.has(key)));reactions.append(b);
  }
  if(keys.length>5||!m.quick){
    const more=button(keys.length?"+":"Реакции",()=>{const ok=live();closeMenu();if(ok)return pickReaction(el,m)});
    more.setAttribute("role","menuitem");more.setAttribute("aria-label","Ещё реакции");
    (keys.length?reactions:actions).append(more);
  }
  reactions.hidden=!keys.length;
  if(!rights){
    actions.append(button("Обновить действия",async()=>{
      closeMenu();
      await loadMenu(el);
      if(el.isConnected&&menuRights(m))openMenu(el,m,trigger,event);
      else if(el.isConnected)toast("Не удалось получить действия сообщения.");
    }));
  }else if(!keys.length&&!actions.children.length){
    actions.append(create("small","Действия недоступны","menuNote"));
  }
  posts.querySelector(".menuTarget")?.classList.remove("menuTarget");
  if(el.classList.contains("bubble"))el.classList.add("menuTarget");
  showContext(trigger,event,"Действия с сообщением");
  if(el.sender&&innerWidth<=760&&el.getBoundingClientRect().bottom>contextBox.getBoundingClientRect().top){
    const text=el.querySelector(".spoiler")?"":m.body?.slice(0,80);
    const hint=[m.out?"Вы":el.sender.name,el.querySelector("time").textContent,text].filter(Boolean);
    menu.prepend(create("div",hint.join(" · "),"menuSource"));
  }
}
window.addEventListener("resize",closeMenu);
let feedCategory="all",feedMode="all",feedCursor=null,pilotStatus=null,activeSeconds=0,lastInput=0;
let sourceCount=null,sourceVersion=0;
let reviewTask="check",includeRead=false,copiesOf="",resumeFeed=false,trial=null,anchor=null;
const directTask=new URLSearchParams(location.hash.slice(1)).get("task")||location.hash.slice(1);
if(["review","check","help","full"].includes(directTask)){
  feedMode="review";
  reviewTask=directTask==="review"?"check":directTask;
}
let hideHints=preference("hideFeedHints",false);
const activeMode=()=>feedMode==="review"&&reviewTask==="help"?"help":feedMode;
const pendingWrites=new Set();
const pendingVotes=new Map();
const retries=new Map();
function retryPending(){
  for(const retry of retries.values())retry();
}
window.addEventListener("online",retryPending);
window.addEventListener("focus",retryPending);
document.addEventListener("visibilitychange",()=>{
  if(!document.hidden)retryPending();
});
function updateSources(count){
  if(!Number.isInteger(count)||sourceCount===count)return false;
  sourceCount=count;sourceVersion++;
  return true;
}
async function writeFeed(path,body){
  sourceVersion++;
  const request=api(path,body);
  pendingWrites.add(request);
  try{
    const status=await request;
    if(body.label!=="seen"&&body.label!=="exposed")updateSources(status.sources);
    return status;
  }finally{
    pendingWrites.delete(request);
    sourceVersion++;
  }
}
function mountedFeedKeys(){
  return [...posts.querySelectorAll("article:not(.replyContext)")].map(el=>el.message?.feedKey)
    .filter(Boolean).slice(0,320).join("");
}
function timelineUrl(cursor=""){
  if(feedMode==="review")return "/api/timeline?mode=review&task="+reviewTask;
  const params=new URLSearchParams({mode:feedMode,category:feedCategory,cursor:cursor.rewind?"":cursor,order:topicOrder.join(",")});
  if(cursor.rewind)params.set("omit",mountedFeedKeys());
  if(feedMode==="selected"){
    if(includeRead)params.set("include_read","true");
    if(copiesOf)params.set("copies_of",copiesOf);
    if(resumeFeed)params.set("resume","true");
  }
  if(trial?.status==="reading"&&trial.mode===feedMode)params.set("trial",trial.id);
  if(groupTopics())params.set("batch",cursor?"12":"4");
  return "/api/timeline?"+params;
}
let aheadPage=null,feedCheckTimer=0;
// A new screen revokes the previous proofs. Retain only the position, then
// restore it after fetching fresh originals and checking access.
const feedPositions=new Map();
function rememberPosition(){
  if(!news||!pilotStatus?.url)return;
  const top=sc.getBoundingClientRect().top;
  const card=[...posts.querySelectorAll("article:not(.replyContext)")].find(el=>
    !el.closest("[hidden]")&&el.getBoundingClientRect().bottom>top+38);
  if(card)feedPositions.set(pilotStatus.url,{key:feedKey(card.message),offset:card.getBoundingClientRect().top-top});
}
function restorePosition(){
  const position=feedPositions.get(pilotStatus.url);
  if(!position)return;
  const card=[...posts.querySelectorAll("article:not(.replyContext)")].find(el=>feedKey(el.message)===position.key);
  if(card)sc.scrollTop+=card.getBoundingClientRect().top-sc.getBoundingClientRect().top-position.offset;
  if(card||!feedCursor)feedPositions.delete(pilotStatus.url);
}
function applyAccess(access){
  if(!access)return;
  const previous=pilotStatus?.access;
  if(pilotStatus)pilotStatus.access=access;
  if(previous?.epoch===access.epoch&&previous.removed.length===access.removed.length&&
     previous.sources.join()===access.sources.join())return;
  const allowed=new Set(access.sources),removed=new Set(access.removed);
  const missing=m=>!allowed.has(m.source)||(m.parts||[m]).some(p=>removed.has(m.source+"/"+p.mid));
  let changed=false;
  for(const card of posts.querySelectorAll("article")){
    const m=card.message;
    if(!missing(m)){
      if(m.replySeries)m.replySeries=m.replySeries.filter(p=>!missing(p));
      if(m.replyTo&&removed.has(m.replyTo.source+"/"+m.replyTo.mid)){
        card.querySelector(".quote")?.remove();
        m.replyTo=null;m.reply="";
      }
      continue;
    }
    const story=card.closest(".story"),section=card.closest(".topicSection");
    if(story){
      // Its heading and actions may hold the removed publication.
      story.replaceWith(...story.querySelectorAll("article"));
    }
    feedKeys.delete(m.source+"/"+m.mid);
    feedObserver.unobserve(card);
    clearPhotos(card);
    for(const player of card.querySelectorAll("video,audio"))unload(player);
    card.remove();
    if(section&&!section.querySelector("article:not(.replyContext)"))section.remove();
    changed=true;
  }
  if(changed)syncReplySeries();
}
function stageNext(id){
  if(!feedCursor||!pilotStatus?.signal||!groupTopics()||id!==epoch||!canRead())return;
  const url=timelineUrl(feedCursor);
  if(aheadPage?.url===url)return;
  // One page of JSON in this window only. No DOM, media requests or read receipts.
  const entry=aheadPage={url,until:performance.now()+15000};
  entry.request=requestPage(url+"&prefetch=true").catch(()=>null);
  setTimeout(()=>{if(aheadPage===entry)aheadPage=null},15000);
}
function queueFeedCheck(id){
  if(id!==epoch||feedMode==="review"||!pilotStatus?.signal)return;
  clearTimeout(feedCheckTimer);
  const delay=pilotStatus.warming||!feedKeys.size||pilotStatus.retry?2200:pilotStatus.queued?5500:15000;
  feedCheckTimer=setTimeout(()=>checkFeed(id),delay);
}
async function checkFeed(id){
  if(id!==epoch||feedMode==="review"||!pilotStatus?.signal)return;
  if(loading||pendingWrites.size||!canRead()||!document.hasFocus())return queueFeedCheck(id);
  const version=sourceVersion;
  const ready=()=>id===epoch&&canRead()&&!pendingWrites.size&&version===sourceVersion&&document.hasFocus();
  try{
    const probe=await api("/api/timeline?check=true");
    if(!ready()||loading||!probe.signal)return;
    if(pilotStatus.access?.epoch!==probe.access?.epoch)return switchView(true,true);
    applyAccess(probe.access);
    if(!groupTopics()||trial||copiesOf||resumeFeed)return;
    if(probe.signal===pilotStatus.signal&&!pilotStatus.retry)return;
    loading=true;
    try{
      // Rewind the cursor when earlier topics become available, excluding mounted posts.
      const known=mountedFeedKeys();
      const page=await requestPage(timelineUrl()+"&omit="+known);
      if(!ready())return;
      const anchor=sc.scrollTop>0?[...posts.querySelectorAll("article")].find(el=>
        !el.closest("[hidden]")&&el.getBoundingClientRect().bottom>sc.getBoundingClientRect().top+38):null;
      const y=anchor?.getBoundingClientRect().top;
      aheadPage=null;
      topicCounts=page.topicCounts||{};
      drawPriorities();
      updateSources(page.sources);
      appendTimeline(page,id,true);
      if(anchor?.isConnected)sc.scrollTop+=anchor.getBoundingClientRect().top-y;
    }finally{if(id===epoch)loading=false}
  }catch(e){
    if(id===epoch&&e.status===401)error(e);
  }finally{queueFeedCheck(id)}
}
async function validatePage(page,id,url){
  if(!page?.signal)return page;
  if(page.items.some(m=>!m.proof))return null;
  if(id!==epoch||document.hidden||pilotStatus?.signal&&pilotStatus.signal!==page.signal)return null;
  const state=await api(url+"&prefetch=true&check=true");
  return id===epoch&&state.signal===page.signal&&state.pageStamp===page.pageStamp?page:null;
}
let feedKeys=new Set();
const themeLabels={politics:"Политика",military:"Военное",economy:"Экономика и финансы",ai:"Искусственный интеллект",
  tech:"Технологии",it:"IT",science:"Наука и космос",health:"Здоровье",games:"Игры и кино",humor:"Юмор",society:"Общество и происшествия",other:"Другое"};
const topicName=k=>k==="pending"?"Ждут разбора":k==="all"?"Все темы":themeLabels[k];
const groupTopics=()=>!["saved","review"].includes(feedMode);
const storedOrder=preference("topicOrder",[]);
let topicOrder=[...new Set([...(Array.isArray(storedOrder)?storedOrder:[]),...Object.keys(themeLabels)])]
  .filter(k=>typeof k==="string"&&Object.hasOwn(themeLabels,k));
for(const [k,after] of [["health","science"],["humor","games"],["military","politics"],["it","tech"]]){
  if(Array.isArray(storedOrder)&&!storedOrder.includes(k)){
    topicOrder.splice(topicOrder.indexOf(k),1);
    topicOrder.splice(topicOrder.indexOf(after)+1,0,k);
  }
}
let topicCounts={};
function changeCount(k,step){
  topicCounts[k]=Math.max(0,(topicCounts[k]||0)+step);
  for(const key of [k,"all"]){
    const jump=ui("priorityList").querySelector('[data-section="'+key+'"] .topicJump');
    if(!jump)continue;
    const n=key==="all"?Object.values(topicCounts).reduce((a,b)=>a+b,0):topicCounts[k];
    const old=jump.querySelector("small");
    if(!n)old?.remove();
    else if(old)old.textContent=n;
    else jump.append(create("small",n));
  }
}
function coveredByBoundary(m){
  const through=pilotStatus?.access?.through?.[m.source];
  return through&&BigInt(m.mid)<=BigInt(through);
}
function countRead(m){
  if(feedMode==="selected"&&(includeRead||copiesOf))return;
  const key=m.source+"/"+m.mid;
  if(marked.has(key))return;
  marked.add(key);
  if(coveredByBoundary(m))return;
  changeCount(m.category,-1);
}
function hidePromotion(card){
  const section=card.closest(".topicSection");
  const block=card.closest(".story")||card;
  const rest=Array.from(block.querySelectorAll("article:not(.replyContext)"),el=>el.message).filter(m=>m!==card.message);
  for(const media of block.querySelectorAll("video,audio"))media.pause();
  const replacement=rest.length?storyBlock(rest):create("div");
  if(!rest.length)replacement.hidden=true;
  block.replaceWith(replacement);
  syncReplySeries();
  if(section)section.hidden=!section.querySelector(":scope > :is(article,.story):not([hidden])");
  schedule();
  return ()=>{
    if(!replacement.isConnected)return;
    if(section)section.hidden=false;
    replacement.replaceWith(block);
    syncReplySeries();
    schedule();
  };
}
function topicRow(k){
  const row=create("div",null,"topicRow");
  row.dataset.section=k;
  const jump=button(topicName(k),()=>{
    feedCategory=k;
    if(picker.open){
      const editor=picker.querySelector(".priorityEditor");
      picker.close();
      if(editor?.commit())return;
    }
    return switchView(true);
  },"topicJump");
  jump.setAttribute("aria-pressed",String(k===feedCategory));
  const n=k==="all"?Object.values(topicCounts).reduce((a,b)=>a+b,0):topicCounts[k];
  if(n)jump.append(create("small",n));
  row.append(jump);
  return row;
}
function drawPriorities(){
  const rail=ui("priorityList");
  if(!groupTopics()||rail.querySelector(".dragging"))return;
  rail.replaceChildren(topicRow("all"),priorityEditor(false));
  if(topicCounts.pending||feedCategory==="pending")rail.append(topicRow("pending"));
}
function priorityEditor(mobile){
  const list=create("div",null,"priorityEditor");
  const order=()=>Array.from(list.children,r=>r.dataset.section);
  function bounds(){
    if(!mobile)return;
    for(const row of list.children){
      row.querySelector(".raise").disabled=!row.previousElementSibling;
      row.querySelector(".lower").disabled=!row.nextElementSibling;
    }
  }
  function commit(){
    const next=order();
    if(next.join()===topicOrder.join())return;
    topicOrder=next;
    remember("topicOrder",topicOrder);
    switchView(true,true).catch(error);
    return true;
  }
  function move(row,dir){
    const next=dir<0?row.previousElementSibling:row.nextElementSibling;
    if(!next)return;
    list.insertBefore(row,dir<0?next:next.nextElementSibling);
    bounds();
    if(!mobile)commit();
    const current=(mobile?list:ui("priorityList")).querySelector('[data-section="'+row.dataset.section+'"]');
    const target=current.querySelector(mobile?(dir<0?".raise":".lower"):".topicJump");
    (target.disabled?current.querySelector("button:enabled"):target).focus();
  }
  for(const k of topicOrder){
    const row=topicRow(k);
    const grip=create("span",null,"grip");
    grip.title="Перетащить";grip.setAttribute("aria-hidden","true");
    if(mobile){
      for(const dir of [-1,1]){
        const b=button(dir<0?"↑":"↓",()=>move(row,dir),dir<0?"raise":"lower");
        b.setAttribute("aria-label",topicName(k)+(dir<0?" выше":" ниже"));row.append(b);
      }
    }else row.title="Перетащи или нажми Alt + ↑ / ↓";
    row.prepend(grip);
    row.onkeydown=e=>{
      if(!e.altKey||!["ArrowUp","ArrowDown"].includes(e.key))return;
      e.preventDefault();move(row,e.key==="ArrowUp"?-1:1);
    };
    list.append(row);
  }
  bounds();
  let held=null,ignoreClick=false;
  list.addEventListener("click",e=>{if(ignoreClick){e.stopPropagation();e.preventDefault()}},true);
  list.onpointerdown=e=>{
    const row=e.target.closest(".topicRow");
    if(!row||!e.isPrimary||e.button!==0||(e.pointerType==="touch"||mobile)&&!e.target.closest(".grip"))return;
    held={row,id:e.pointerId,y:e.clientY,next:row.nextElementSibling};
  };
  list.onpointermove=e=>{
    if(!held||e.pointerId!==held.id)return;
    const {row,id,y}=held;
    if(!held.active){
      if(Math.abs(y-e.clientY)<5)return;
      list.setPointerCapture(id);held.active=true;row.classList.add("dragging");
    }
    const area=mobile?list.parentElement:ui("topicRail");
    const box=area.getBoundingClientRect();
    if(e.clientY<box.top+28)area.scrollTop-=14;
    if(e.clientY>box.bottom-28)area.scrollTop+=14;
    const at=Array.from(list.children).find(r=>{
      const b=r.getBoundingClientRect();return r!==row&&b.top+b.height/2>e.clientY;
    });
    if(at!==row.nextElementSibling)list.insertBefore(row,at||null);
  };
  function finish(cancel){
    const h=held;held=null;
    if(!h?.active)return;
    h.row.classList.remove("dragging");
    ignoreClick=true;setTimeout(()=>ignoreClick=false,0);
    if(cancel)list.insertBefore(h.row,h.next);
    else if(!mobile)commit();
    bounds();
  }
  list.onpointerup=()=>finish(false);
  list.onpointercancel=()=>finish(true);
  // Touch starts with implicit capture on the grip. Its loss bubbles to the
  // list when we take over, and must not cancel the drag we just started.
  list.onlostpointercapture=e=>{if(e.target===list)finish(true)};
  list.onkeydown=e=>{if(e.key==="Escape"&&held){e.preventDefault();finish(true)}};
  list.commit=commit;
  return list;
}
ui("orderTopics").onclick=()=>{
  dialog("Темы ленты");
  const wrap=create("div",null,"prioritySheet");
  const editor=priorityEditor(true);
  wrap.append(topicRow("all"),editor);
  if(topicCounts.pending||feedCategory==="pending")wrap.append(topicRow("pending"));
  pickerBody.append(wrap,button("Готово",()=>{picker.close();editor.commit()},"primary"));
};

function placeTopic(block,m){
  const k=m.category||"pending",order=[...topicOrder,"pending"];
  let section=posts.querySelector('.topicSection[data-section="'+k+'"]');
  if(!section){
    section=create("section",null,"topicSection");section.dataset.section=k;
    section.append(create("h2",topicName(k),"topicHeading"));
    const next=Array.from(posts.children).find(el=>el.matches("button")||
      (el.matches(".topicSection")&&order.indexOf(el.dataset.section)>order.indexOf(k)));
    posts.insertBefore(section,next||null);
  }
  block.dataset.date=m.published;
  section.hidden=false;
  const later=Array.from(section.children).find(el=>Number(el.dataset.date)>m.published);
  section.insertBefore(block,later||null);
}
function topicButtonLabel(b,m){
  if(!b)return;
  b.textContent=topicName(m.category||"pending");
  b.title="Изменить тему"+(m.manualTopic?" · выбрана вручную":"");
  b.setAttribute("aria-label",b.title+" · "+b.textContent);
}
function refreshSeriesTopics(items,labels,{topicCounts:counts,topics},original){
  // A context row can become a primary card while the request is in flight.
  const changes=new Map(items.map((m,i)=>[m.source+"/"+m.mid,{m,label:labels[i]}]));
  const blocks=new Set(),sections=new Set();
  const update=m=>{
    const change=changes.get(m.source+"/"+m.mid);
    if(!change||change.m.revision!==m.revision)return false;
    m.manualTopic=change.label;
    m.broadTopic=change.m.broadTopic;
    return true;
  };
  for(const card of posts.querySelectorAll("article:not(.replyContext)")){
    const m=card.message;
    for(const entry of m.replySeries||[])update(entry);
    if(update(m))blocks.add(card.closest(".story")||card);
  }
  const anchor=[...posts.querySelectorAll("article:not(.replyContext)")].find(card=>
    !card.closest("[hidden]")&&!blocks.has(card.closest(".story")||card)&&
    card.getBoundingClientRect().bottom>sc.getBoundingClientRect().top+38);
  const top=anchor?.getBoundingClientRect().top;
  for(const block of blocks){
    const cards=block.matches("article")?[block]:[...block.querySelectorAll("article:not(.replyContext)")];
    const first=cards[0].message;
    const resolved=cards.find(c=>c.message.source===items[0].source&&topics?.[c.message.mid]);
    const topic=resolved?topics[resolved.message.mid]:
      cards.find(c=>c.message.manualTopic)?.message.manualTopic||first.predicted||original;
    sections.add(block.closest(".topicSection"));
    for(const card of cards){
      card.message.category=topic;
      topicButtonLabel(card.querySelector(".editTopic"),card.message);
    }
    if(feedCategory==="all")placeTopic(block,first);
    else{
      block.hidden=topic!==feedCategory;
      if(block.hidden)for(const media of block.querySelectorAll("audio,video"))media.pause();
    }
  }
  if(counts){topicCounts=counts;drawPriorities()}
  // Make restored anchors visible before rebuilding their context.
  for(const section of sections)section.hidden=false;
  syncReplySeries();
  posts.querySelector(".topicEmpty")?.remove();
  for(const section of sections){
    if(section.querySelector(":scope > :is(article,.story):not([hidden],.replyContext)"))section.hidden=false;
    else if(feedCategory==="all")section.remove();
    else{
      section.hidden=true;
      if(!feedCursor)section.after(create("p","В этой теме больше нет публикаций.","topicEmpty feedHint"));
    }
  }
  if(anchor?.isConnected)sc.scrollTop+=anchor.getBoundingClientRect().top-top;
  schedule();
}
function chooseTopic(el){
  const job=seriesLoads.get(el);
  if(job){
    job.near=true;
    job.openTopic=dialogRun;
    drainSeries();
    return;
  }
  const block=el.closest(".story")||el;
  const series=el.topicSeries;
  const cards=series||(block===el?[el]:Array.from(block.querySelectorAll("article:not(.replyContext)")));
  const items=cards.map(card=>card.message);
  const prev=items.map(m=>m.manualTopic??null),broad=items.map(m=>!!m.broadTopic);
  const first=(series?cards.find(c=>!c.matches(".replyContext")):cards[0]).message;
  const original=first.category,mode=feedMode,view=epoch;
  const title=series?"Тема серии · "+items.length:
    items.length>1?"Тема сюжета · "+items.length+" постов":"Изменить тему";
  const run=dialog(title),box=create("div",null,"topicChooser");
  pickerBody.append(box);
  const revisions=items.map(m=>m.revision);
  const stamps=items.map(m=>m.topicStamp??m.menuStamp);
  let expected=prev;
  async function apply(labels,category,undo=false){
    if(box.inert&&!undo)return;
    if(!undo&&(series||el.topicSeries)&&(
      !el.isConnected||el.topicSeries?.length!==cards.length||cards.some((c,i)=>c!==el.topicSeries?.[i])
    )){
      ui("problem").textContent="Состав серии изменился. Открой выбор темы ещё раз.";
      return;
    }
    if(run===dialogRun)ui("problem").textContent="";
    box.querySelector(".topicUpdate")?.remove();
    box.inert=true;
    let result;
    try{
      result=await writeFeed("/api/pilot/topic",{topicSchema:2,series:series?mode:undefined,items:items.map(({source,mid},i)=>({
        source,mid,revision:revisions[i],stamp:stamps[i],category:labels[i],expected:series?expected[i]:undefined,
        expectedBroad:(broad[i]||series)?!undo&&broad[i]:undefined,
        restoreBroad:undo&&broad[i]?true:undefined
      }))});
    }catch(e){
      box.inert=false;
      if(series&&e.status===409&&e.detail?.reason==="edited"){
        const msg="Один из постов изменился. Обнови ленту и проверь серию.";
        if(run===dialogRun)ui("problem").textContent=msg;else toast(msg);
        return;
      }
      if(e.status===409&&e.detail?.reason==="edited"&&run===dialogRun){
        const d=e.detail,i=items.findIndex(m=>m.source===d.source&&String(m.mid)===d.mid);
        if(i>=0){
          const note=create("div",null,"topicUpdate");
          const confirm=button("Применить к новой версии · "+topicName(category),()=>{
            revisions[i]=d.revision;
            stamps[i]=d.stamp;
            prev[i]=null;broad[i]=false;
            return apply(labels,category);
          });
          note.append(create("strong","Публикация обновлена"),create("p",d.preview||items[i].name),confirm);
          box.prepend(note);box.scrollTop=0;confirm.focus();
          return;
        }
      }
      const msg=e.status===409&&typeof e.detail==="string"?e.message:
        undo?"Не удалось отменить изменение темы.":"Не удалось сохранить тему. Повтори попытку.";
      if(run===dialogRun)ui("problem").textContent=msg;else toast(msg);
      return;
    }
    if(run===dialogRun)picker.close();
    items.forEach((m,i)=>{m.broadTopic=undo&&broad[i]});
    if(series){
      if(view!==epoch)return;
      expected=labels;
      aheadPage=null;
      refreshSeriesTopics(items,labels,result,original);
      if(feedCursor){
        feedCursor={rewind:true};
        moreTimeline(view).catch(error);
      }
      if(undo)toast("Темы серии восстановлены");
      else toast("Тема серии · "+topicName(category),()=>apply(prev,original,true));
      return;
    }
    if(!block.isConnected)return;
    const old=first.category;
    cards.forEach((card,i)=>{
      Object.assign(items[i],{category,manualTopic:labels[i],revision:revisions[i],topicStamp:stamps[i]});
      topicButtonLabel(card.querySelector(".editTopic"),items[i]);
    });
    if(old!==category){
      const unread=items.filter(m=>!marked.has(m.source+"/"+m.mid)).length;
      topicCounts[old]=Math.max(0,(topicCounts[old]||0)-unread);
      topicCounts[category]=(topicCounts[category]||0)+unread;
      drawPriorities();
      const previous=block.closest(".topicSection");
      const anchor=Array.from(posts.querySelectorAll("article:not(.replyContext)")).find(card=>
        !block.contains(card)&&card.getBoundingClientRect().bottom>sc.getBoundingClientRect().top+38);
      const y=anchor?.getBoundingClientRect().top;
      const filter=feedCategory;
      if(filter==="all"){
        placeTopic(block,first);
      }else{
        block.hidden=category!==filter;
        if(block.hidden)for(const media of block.querySelectorAll("audio,video"))media.pause();
        previous.hidden=!previous.querySelector(":scope > :is(article,.story):not([hidden],.replyContext)");
        posts.querySelector(".topicEmpty")?.remove();
        if(previous.hidden&&!feedCursor)previous.after(create("p","В этой теме больше нет публикаций.","topicEmpty feedHint"));
      }
      syncReplySeries();
      if(filter==="all"&&!previous.querySelector("article:not(.replyContext)"))previous.remove();
      if(anchor)sc.scrollTop+=anchor.getBoundingClientRect().top-y;
      schedule();
    }
    if(!undo)toast("Тема · "+topicName(category),()=>apply(prev,original,true));
    else toast("Тема восстановлена");
  }
  for(const k of topicOrder){
    const b=button(topicName(k),()=>apply(items.map(()=>k),k));
    b.dataset.section=k;b.setAttribute("aria-pressed",String(k===original));box.append(b);
  }
  if(prev.some(Boolean))box.append(button("Вернуть выбор модели",()=>apply(items.map(()=>null),first.predicted||"pending")));
}
function touchActivity(){if(news||chat?.active)lastInput=Date.now()}
for(const event of ["wheel","touchmove","pointerdown","keydown"])sc.addEventListener(event,touchActivity,{passive:true});
function readingIntent(e){
  if(!e.isTrusted||!news||!posts.querySelector("article")||e.target.closest("textarea,input,select,[contenteditable]"))return;
  if(e.type==="wheel"&&(!e.deltaY||e.ctrlKey||e.shiftKey))return;
  if(e.type==="keydown"&&(!["PageDown","PageUp","ArrowDown","ArrowUp","Home","End"," "].includes(e.key)||
      e.target.closest("button,a,video,audio")))return;
  startReading();
}
for(const event of ["wheel","touchmove","keydown"])sc.addEventListener(event,readingIntent,{passive:true});
let activeReferences=[],reviewTimingTask=null;
const timingRequests=new Map(),lostTimings=new Set(),trialDevices=new Map();
const deviceKey=id=>"pilot.device."+id;
const trialDevice=id=>trialDevices.get(id)??preference(deviceKey(id),null);
const timingOpen=()=>news&&feedMode!=="saved"&&reviewTimingTask!=="window"&&reviewTimingTask!=="full"&&
  trial&&trial.status!=="due"&&(trial.until==null||Date.now()<trial.until*1000);
const timingKey=id=>"pilot.incomplete."+id;
const incompleteTiming=id=>lostTimings.has(id)||preference(timingKey(id),false);
function markIncomplete(id){
  if(!id||lostTimings.has(id))return;
  lostTimings.add(id);
  remember(timingKey(id),true);
  api("/api/feed/control",{action:"incomplete",trial:id}).catch(()=>{});
}
function updateReferences(references){
  if(activeReferences.length===references.length&&activeReferences.every((m,i)=>
    m.source===references[i].source&&m.mid===references[i].mid&&m.revision===references[i].revision))return;
  flushActivity();
  activeReferences=references;
}
function flushActivity(){
  if(!activeSeconds)return;
  const seconds=activeSeconds;
  activeSeconds=0;
  const mode=news?feedMode:"telegram";
  const body={mode,seconds};
  if(mode==="review")body.task=reviewTimingTask||reviewTask;
  if(!timingOpen())return api("/api/pilot/time",body).catch(error);
  body.trial=trial.id;
  body.device=trialDevice(body.trial);
  body.references=mode==="review"?[]:activeReferences;
  const request=api("/api/pilot/time",body).catch(e=>{
    markIncomplete(body.trial);
    error(e);
  }).finally(()=>timingRequests.delete(request));
  timingRequests.set(request,body.trial);
  return request;
}
setInterval(()=>{
  if(!controlling&&(news||chat?.active)&&canRead()&&document.hasFocus()&&Date.now()-lastInput<30000&&posts.querySelector("article,.reviewSummary")){
    if(timingOpen()&&feedMode!=="review"&&!activeReferences.length)return;
    if(++activeSeconds>=15)flushActivity();
  }
},1000);
document.addEventListener("visibilitychange",()=>{if(document.hidden)flushActivity()});
window.addEventListener("pagehide",()=>{
  flushActivity();
  for(const id of timingRequests.values())markIncomplete(id);
});
window.addEventListener("hubresume",()=>{
  retryPending();
  flushActivity();
  watchUnread();
  schedule();
});
function showMode(mode,task="check"){
  flushActivity();
  feedMode=mode;reviewTask=task;copiesOf="";resumeFeed=false;includeRead=false;
  return switchView(true);
}
ui("modes").onclick=e=>{
  const b=e.target.closest("button");if(!b)return;
  b.scrollIntoView({inline:"nearest",block:"nearest"});
  showMode(b.dataset.mode).catch(error);
};
ui("reloadFeed").onclick=()=>switchView(true,true).catch(error);
ui("savedPosts").onclick=()=>showMode(feedMode==="saved"?"all":"saved").catch(error);
function feedNotice(){
  const hint=ui("feedNotice");
  hint.replaceChildren();
  hint.hidden=feedMode==="review";
  if(hint.hidden)return;
  const note=feedMode==="all"?(readingStarted?"Telegram отмечает прочитанным до этого поста в канале.":"Прокрути, чтобы начать чтение. В Telegram — до этого поста в канале."):
    feedMode==="selected"?"Чтение сохраняется только в подборке.":"Чтение здесь не меняет статус в Telegram.";
  hint.append(create("span",note));
  if(feedMode==="all"&&!readingStarted)hint.append(button("Начать",()=>{touchActivity();startReading()},"primary"));
  if(feedMode==="selected"){
    if(copiesOf||resumeFeed)hint.append(button("К подборке",()=>showMode("selected")));
    else{
      hint.append(button(includeRead?"Скрыть прочитанные":"Прочитанные",()=>{
        includeRead=!includeRead;
        return switchView(true,true);
      }));
      if(anchor&&!trial)hint.append(button("Продолжить",()=>{
        resumeFeed=true;
        return switchView(true,true);
      }));
    }
  }
  if(trial?.status==="reading"&&trial.mode===feedMode)hint.append(button("Завершить порцию",()=>control("finish")));
}
const reviewRoles={new:"Новое событие",copy:"Повтор",update:"Существенное продолжение"};
const reviewAnswers={yes:"Да",no:"Нет",skip:"Не могу оценить"};
function roleEditor(host,data,prior){
  const role=create("select"),parent=create("select");
  role.ariaLabel="Роль публикации";parent.ariaLabel="Ранее отмеченная публикация";
  role.add(new Option(reviewRoles.new,"new"));
  if(prior.length){
    role.add(new Option(reviewRoles.copy,"copy"));
    role.add(new Option(reviewRoles.update,"update"));
    for(const item of prior)parent.add(new Option(item.title,item.question));
    if(prior.some(item=>item.question===data.parent)){
      parent.value=data.parent;
      role.value=data.role;
    }
    host.append(role,parent);
  }else host.append(create("small",reviewRoles.new));
  const update=()=>{
    data.role=role.value;
    parent.hidden=role.value==="new";
    data.parent=parent.hidden?undefined:parent.value;
  };
  parent.onchange=role.onchange=()=>{touchActivity();update()};
  update();
}
function renderWindowSummary(progress){
  const summary=create("section",null,"reviewSummary"),links=[],prior=[];
  for(const item of progress.summary){
    const {question,title,original,answer}=item;
    if(!original){
      summary.append(create("p",title+" · Недоступно","feedHint"));
      continue;
    }
    const card=article(original),details=create("section",null,"reviewTask");
    details.append(create("h3",title+" · "+(reviewAnswers[answer]||"Не могу оценить")));
    if(["yes","no"].includes(answer)){
      const link={question,role:item.role||"new",parent:item.parent||null};
      roleEditor(details,link,prior);
      links.push(link);
      prior.push({question,title});
    }
    card.append(details);
    summary.append(card);
  }
  windowActions(summary,progress.day,links);
  posts.append(summary);
  schedule();
}
function windowActions(host,day,links){
  const actions=create("div",null,"windowActions");
  actions.append(button("Подтвердить разбор",()=>control("confirm",{
    day,links:links?.map(link=>({...link,parent:link.parent??null}))
  }),"primary"),
    button("Пропустить разбор",()=>control("skip_window",{day})),
    create("p","Оценки сохранятся. Без разбора связи между событиями останутся неизвестными.","feedHint"));
  host.append(actions);
}
function renderReview(page){
  const help=reviewTask==="help",progress=page.progress||{},m=page.items?.[0];
  reviewTimingTask=progress.window?"window":reviewTask;
  const nav=create("div",null,"reviewNav");
  for(const [key,name] of [["check","Проверить отбор"],["help","Помочь подборке"],["full","Полная сверка"]]){
    const b=button(name,()=>showMode("review",key));
    b.setAttribute("aria-pressed",String(reviewTask===key));
    nav.append(b);
  }
  nav.append(button("Отчёт",showReport));
  posts.append(nav,create("p","Ответы не отмечают посты прочитанными ни в ленте, ни в Telegram.","feedHint"));
  if(!m?.question){
    const done=progress.total>0;
    const end=create("section",null,"feedEmpty");
    end.append(create("h2",done?help?"Спасибо за помощь":"Сверка завершена":"Пока нет вопросов"));
    if(progress.day)end.append(create("p",progress.day+" · UTC · "+progress.done+" из "+progress.total));
    if(progress.window&&progress.skipped){
      end.append(create("p","Разбор пропущен. Оценки сохранены."));
    }else if(progress.window&&progress.needsConfirmation===false){
      end.append(create("p","Разбор подтверждён."));
    }else if(progress.window&&progress.summary?.length){
      if(progress.needsConfirmation&&progress.summary.some(item=>Object.hasOwn(item,"original"))){
        posts.append(end);
        renderWindowSummary(progress);
      }else{
        for(const {title,role,parentTitle,answer,original} of progress.summary){
          const text=original===null?title+" · Недоступно":[title,reviewAnswers[answer],reviewRoles[role],parentTitle].filter(Boolean).join(" · ");
          end.append(create("p",text));
        }
        if(progress.needsConfirmation)windowActions(end,progress.day);
      }
    }
    const next=create("div",null,"reviewNext");
    if(!help)next.append(button("Помочь подборке",()=>showMode("review","help")));
    next.append(button("К подборке",()=>showMode("selected")),button("Читать всё",()=>showMode("all")));
    if(end.isConnected)posts.append(next);
    else{end.append(next);posts.append(end)}
    return;
  }
  const card=article(m),task=create("section",null,"reviewTask");
  const heading=help?"Хочешь чаще видеть похожие публикации?":"Этот пост стоило включить в подборку на тот момент?";
  const info=progress.day+" · UTC · "+(progress.done+1)+" из "+progress.total;
  task.append(create("small",info+(progress.window?" · Полное окно":"")));
  if(!help&&progress.blind===false)task.append(create("p","Ты уже мог видеть этот пост."));
  task.append(create("h3",heading));
  const options=create("div",null,"reviewAnswers");
  const details=create("div",null,"reviewDetails");
  const view=epoch;
  let pending=false;
  const submit=async data=>{
    if(pending||view!==epoch)return;
    pending=true;
    const payload={question:m.question,stamp:m.menuStamp,important:false,...data};
    task.inert=true;
    try{
      await writeFeed("/api/feed/answer",payload);
      if(view===epoch)await switchView(true);
    }catch(e){
      if(view!==epoch)return;
      if(e.status===409||e.status===403||e.status===404){
        task.replaceChildren(create("p","Вопрос изменился или стал недоступен."),button("Обновить",()=>switchView(true)));
      }else if(e.status===401)error(e);
      else{
        details.replaceChildren(create("p","Ответ не подтверждён."),button("Повторить",()=>submit(data)));
      }
    }finally{pending=false;task.inert=false}
  };
  function choose(answer){
    touchActivity();
    if(answer==="skip"||answer==="yes"&&help)return submit({answer});
    const data={answer};
    details.replaceChildren();
    if(answer==="yes"){
      const label=create("label","Важно не пропустить"),check=create("input");
      check.type="checkbox";check.onchange=()=>data.important=check.checked;
      label.prepend(check);details.append(label);
    }else{
      const reason=create("select");reason.ariaLabel="Причина";
      reason.add(new Option("Без уточнения",""));
      for(const [key,name] of feedReasons)reason.add(new Option(name,key));
      reason.onchange=()=>data.reason=reason.value||undefined;
      details.append(reason);
    }
    if(progress.window)roleEditor(details,data,progress.prior||[]);
    const save=button("Сохранить ответ",()=>submit(data),"primary");
    details.append(save);save.focus({preventScroll:true});
    details.scrollIntoView({block:"nearest"});
  }
  for(const [key,name] of [["yes","Да"],["no","Нет"],["skip",help?"Пропустить":"Не могу оценить"]]){
    const b=button(name,()=>choose(key));
    b.dataset.answer=key;options.append(b);
  }
  task.append(options,details);card.append(task);posts.append(card);
  schedule();
}
async function showReport(trigger){
  flushActivity();
  const box=feedPanel("Отчёт о подборке",trigger),run=dialogRun;
  box.append(create("p","Загружаем отчёт…"));
  try{
    const report=await api("/api/feed/report");
    if(run===dialogRun&&picker.open)renderReport(box,report);
  }catch(e){if(run===dialogRun)warn(e)}
}
function renderReport(box,report){
  box.replaceChildren();
  const active=report.trial;
  if(!active)box.append(create("h3","Версия подборки · "+report.variant));
  if(report.paused&&!report.lines?.some(line=>line.includes("приостановлено")))box.append(create("p","Сравнение приостановлено."));
  for(const line of report.lines||[])box.append(create("p",line));
  for(const section of report.sections||[]){
    const details=create("details");
    details.append(create("summary",section.title));
    for(const line of section.lines)details.append(create("p",line));
    box.append(details);
  }
  if(report.canStart){
    box.append(create("p","Читай и отвечай на вопросы на одном устройстве. При смене устройства порция не войдёт в сравнение."),
      button("Начать измерение",()=>control("start"),"primary"));
  }
  if(active&&(active.otherDevice||!trialDevice(active.id))){
    box.append(create("p","Измерение начато на другом устройстве. Для зачёта вернись на него."));
  }
  if(active?.status==="reading"){
    box.append(button("Продолжить чтение",()=>{picker.close();return showMode(active.mode)}));
    box.append(button("Завершить порцию",()=>control("finish")));
  }
  if(active?.status==="pending")box.append(create("p","Через сутки можно указать время поиска вне Hub."));
  if(active?.status==="due"){
    const field=create("label","Пришлось искать пропущенное вне Hub?"),minutes=create("input");
    minutes.type="number";minutes.min=1;minutes.max=1440;minutes.step=1;minutes.required=true;
    minutes.placeholder="Минуты";minutes.ariaLabel="Минуты поиска";
    field.append(minutes);
    box.append(field,button("Нет",()=>control("followup",{minutes:0})),
      button("Да, сохранить минуты",()=>{if(minutes.reportValidity())return control("followup",{minutes:minutes.valueAsNumber})}),
      button("Не знаю",()=>control("followup",{minutes:null})));
  }
  if(active)box.append(button("Отменить тройку",()=>control("cancel")));
  if(report.applicable?.length){
    box.append(create("h3","Ответы для обучения"));
    for(const item of report.applicable)box.append(button("Применить · "+item.title,()=>control("apply",{question:item.question})));
  }
  if(!active){
    const action=report.paused?"resume":"rollback";
    const label=report.paused?"Возобновить сравнение":"Остановить сравнение и вернуть A";
    box.append(button(label,()=>{
      const confirm=button(report.paused?"Подтвердить возобновление":"Подтвердить остановку",()=>control(action),"primary");
      const note=report.paused?"Фоновое сравнение возобновится.":"Фоновое сравнение остановится. Подборка вернётся к версии A.";
      box.replaceChildren(create("p",note),confirm,button("Отмена",()=>renderReport(box,report)));
      confirm.focus();
    }));
  }
}
let controlling=false;
async function control(action,data={}){
  if(controlling)return;
  controlling=true;
  const view=epoch;
  try{
    await flushActivity();
    const finalizing=action==="finish"||action==="followup";
    if(finalizing)await Promise.allSettled([...timingRequests.keys()]);
    if(view!==epoch)return;
    const windowAction=action==="confirm"||action==="skip_window";
    const payload=windowAction?{action,...data}:{action,trial:trial?.id,...data};
    if(action==="start")payload.device=crypto.randomUUID().replaceAll("-","");
    if(finalizing){
      payload.device=trialDevice(payload.trial);
      if(payload.trial&&incompleteTiming(payload.trial))payload.incomplete=true;
    }
    const report=await writeFeed("/api/feed/control",payload);
    if(action==="start"&&report.trial?.id){
      trialDevices.set(report.trial.id,payload.device);
      remember(deviceKey(report.trial.id),payload.device);
    }
    if(view!==epoch)return;
    trial=report.trial;
    if(finalizing&&(payload.incomplete||!payload.device))toast("Замер неполный. Порция исключена из сравнения.");
    if(windowAction){
      await switchView(true);
      toast(action==="confirm"?"Разбор подтверждён":"Разбор пропущен. Оценки сохранены.");
    }else if(action==="start"&&trial?.mode){
      picker.close();
      await showMode(trial.mode);
    }else if(picker.open&&pickerBody.querySelector(".feedPanel"))renderReport(pickerBody.querySelector(".feedPanel"),report);
    else{
      feedNotice();
      if(!payload.incomplete&&payload.device)toast("Порция завершена");
    }
  }catch(e){
    if((action==="confirm"||action==="skip_window")&&view===epoch&&[403,404,409].includes(e.status)){
      posts.replaceChildren();
      pilotEmpty("Разбор изменился","Получить доступные публикации заново.","Обновить",()=>switchView(true));
    }else if(picker.open)warn(e);else error(e);
  }
  finally{controlling=false}
}
function pilotEmpty(title,description,label,action){
  const box=create("section",null,"feedEmpty");
  box.append(create("h2",title),create("p",description),button(label,action,"primary"));
  posts.append(box);
}
async function openTimeline(id,force,enteringMode){
  feedKeys=new Set();feedCursor=null;pilotStatus=null;
  ui("feedNotice").hidden=true;
  const slow=setTimeout(()=>{if(id===epoch)empty("Собираем непрочитанное…")},350);
  try{
    await enteringMode;
    if(pendingWrites.size)await Promise.allSettled([...pendingWrites]);
    if(id!==epoch)return;
    const report=await api("/api/feed/report").catch(e=>{
      if(e.status===404||e.status===405)return {};
      throw e;
    });
    if(id!==epoch)return;
    trial=report.trial;anchor=report.anchor;
    if(trial?.status==="reading"&&feedMode==="all"&&!force&&trial.mode!==feedMode){
      feedMode=trial.mode;
      await enterMode(feedMode);
      if(id!==epoch)return;
    }
    for(const b of ui("modes").children)b.setAttribute("aria-pressed",String(b.dataset.mode===feedMode));
    ui("savedPosts").setAttribute("aria-pressed",String(feedMode==="saved"));
    ui("savedPosts").textContent=feedMode==="saved"?"★":"☆";
    const url=timelineUrl();
    const page=await requestPage(url);
    if(id!==epoch)return;
    updateSources(page.sources);
    posts.replaceChildren();
    if(feedMode==="review"){
      renderReview(page);
      return;
    }
    feedNotice();
    topicCounts=page?.topicCounts||{};
    drawPriorities();
    if(sourceCount===0&&feedMode!=="saved"){
      pilotEmpty("Выбери первый канал","В Telegram нажми «Интересно» или «Неинтересно» под публикацией. Канал попадёт в «На разбор», а его непрочитанные посты появятся здесь.","Открыть Telegram",()=>switchView(false));
      return;
    }
    pilotStatus={url,access:page.access};
    if(feedMode==="saved")posts.append(create("p","Закладки · сохранённые оригиналы","feedHint"));
    appendTimeline(page,id,true);
  }catch(e){
    if(id!==epoch)return;
    posts.replaceChildren();pilotEmpty("Лента недоступна","Не удалось получить публикации. Оценки сохранены.","Повторить",()=>switchView(true));
    if(groupTopics()&&(!e.status||e.status>=500)){
      const retry=()=>{
        if(id!==epoch||!news)return;
        if(canRead()&&document.hasFocus())switchView(true,force).catch(error);
        else feedCheckTimer=setTimeout(retry,4000);
      };
      feedCheckTimer=setTimeout(retry,4000);
    }
    throw e;
  }finally{clearTimeout(slow)}
}
function originalCard(m){
  const el=article(m);
  feedObserver.observe(el);
  el.dataset.date=m.published;
  const save=button("",async()=>{
    save.disabled=true;
    try{
      const result=await api("/api/pilot/bookmark?"+new URLSearchParams({source:m.source,mid:m.mid,save:String(!m.savedPost)}),{});
      m.savedPost=result.saved;draw();
      toast(result.saved?"В закладках":"Закладка удалена");
    }finally{save.disabled=false}
  },"savePost");
  function draw(){
    save.textContent=m.savedPost?"★":"☆";save.setAttribute("aria-pressed",String(!!m.savedPost));
    save.title=m.savedPost?"Убрать из закладок":"В закладки";save.setAttribute("aria-label",save.title);
  }
  draw();el.querySelector(".by").append(save);
  const status=create("div",null,"feedStatus");
  const header=el.querySelector(".by");
  header.append(status);
  el.drawStatus=()=>{
    status.replaceChildren();
    if(!hideHints&&feedMode!=="saved"){
      const label=m.ad?"Возможная реклама":m.isCopy?"Копия в сюжете":m.picked?"В подборке":m.picked===false?"Ниже порога":null;
      if(label)status.append(create("small",label,"feedMark"));
      if(m.earlier>0&&feedMode==="all")status.append(create("small","Ранее в канале · ещё "+m.earlier));
    }
    if(m.selectedRead)status.append(create("small","Читали в подборке"));
    if(m.copies>0&&feedMode==="selected"&&!copiesOf)status.append(button("Копии · "+m.copies,()=>{
      copiesOf=m.feedKey;
      return switchView(true);
    }));
    status.hidden=!status.children.length;
  };
  el.drawStatus();
  return el;
}
function prepareStory(group,write){
  const chosen=new Set(group);
  const draft=create("textarea");
  draft.setAttribute("aria-label","Текст статьи");
  draft.placeholder="Заголовок, подводка и твой текст";
  function edit(){
    dialog(write?"Своя статья":"Серия оригиналов");
    const body=create("div",null,"pilotBody");
    body.append(create("p",write?"В конце добавятся имена и публичные ссылки. Вложения останутся в оригиналах.":"Публикации уйдут по очереди с указанием авторов. При ошибке серия остановится."));
    if(write)body.append(draft);
    const next=button("Выбрать адресата",()=>{
      const originals=group.filter(m=>chosen.has(m)).map(m=>({source:m.source,mids:(m.parts||[m]).map(x=>x.mid)}));
      return forwardFrom(group[0],false,false,null,{originals,text:write?draft.value:null,edit});
    },"primary");
    function validate(){next.disabled=!chosen.size||(write&&!draft.value.trim())}
    draft.oninput=validate;
    for(const m of group){
      const row=create("label",null,"pickRow"),box=create("input");box.type="checkbox";box.checked=chosen.has(m);
      box.onchange=()=>{if(box.checked)chosen.add(m);else chosen.delete(m);validate()};
      row.append(box,create("span",m.name));body.append(row);
    }
    validate();pickerBody.append(body,next);
    if(write)draft.focus();
  }
  edit();
}
function storyBlock(group){
  if(group.length===1)return originalCard(group[0]);
  const section=create("section",null,"story");
  const lead=group.find(m=>m.body?.trim())||group[0];
  const first=lead.body?.trim().split(/\n|(?<=[.!?])\s/u)[0]||"Одно событие";
  const head=create("div",null,"storyHeading");
  const split=button("Разделить",async()=>{
    await api("/api/pilot/split?event="+encodeURIComponent(lead.story),{});
    if(!section.isConnected)return;
    section.replaceWith(...section.querySelectorAll("article:not(.replyContext)"));
    syncReplySeries();
    toast("Публикации разделены",async()=>{
      await api("/api/pilot/split?undo=true&event="+encodeURIComponent(lead.story),{});
      await switchView(true,true);
    });
  });
  head.append(create("small",group.length+(group.length<5?" источника":" источников")+" · по сообщению «"+lead.name+"»"),split);
  section.append(head,create("h2",first.length>116?first.slice(0,113)+"…":first));
  for(const m of group)section.append(originalCard(m));
  if(!group.every(canExport))return section;
  const actions=create("div",null,"storyActions");
  actions.append(button("Переслать серию",()=>prepareStory(group,false)),button("Своя статья",()=>prepareStory(group,true)));
  section.append(actions);
  return section;
}
const seriesLoads=new Map();
let seriesObserver,seriesHeight=0,seriesActive=0;
function observeSeries(){
  const height=sc.clientHeight;
  if(!height||height===seriesHeight)return;
  seriesHeight=height;
  seriesObserver?.disconnect();
  seriesObserver=new IntersectionObserver(entries=>{
    for(const {target,isIntersecting} of entries){
      const job=seriesLoads.get(target);
      if(job)job.near=isIntersecting;
    }
    drainSeries();
  },{root:sc,rootMargin:height*2+"px 0px"});
  for(const el of seriesLoads.keys())seriesObserver.observe(el);
}
function queueSeries(cards){
  for(const el of seriesLoads.keys()){
    if(!el.isConnected){seriesObserver?.unobserve(el);seriesLoads.delete(el)}
  }
  for(const el of cards){
    const m=el.message;
    if(typeof m.replyRef!=="string"||!m.replyRef||Array.isArray(m.replySeries)||seriesLoads.has(el))continue;
    seriesLoads.set(el,{m,ref:m.replyRef,source:m.source,id:epoch});
    seriesObserver?.observe(el);
  }
  if(seriesLoads.size)observeSeries();
}
function drainSeries(){
  if(document.hidden)return;
  for(const [el,job] of seriesLoads){
    const {id,m,ref,source}=job;
    if(!el.isConnected||id!==epoch||el.message!==m||m.source!==source||m.replyRef!==ref||Array.isArray(m.replySeries)){
      seriesObserver.unobserve(el);seriesLoads.delete(el);
      continue;
    }
    if(job.result){
      seriesLoads.delete(el);seriesObserver.unobserve(el);
      const anchor=sc.scrollTop>0?[...posts.querySelectorAll("article")].find(card=>
        !card.closest("[hidden]")&&card.getBoundingClientRect().bottom>sc.getBoundingClientRect().top+38):null;
      const top=anchor?.getBoundingClientRect().top;
      m.replySeries=job.result;
      if(m.replySeries.length){
        syncReplySeries();
        if(anchor?.isConnected)sc.scrollTop+=anchor.getBoundingClientRect().top-top;
        schedule();
      }
      if(job.openTopic===dialogRun&&!picker.open&&!el.closest("[hidden]"))chooseTopic(el);
    }else if(job.near&&!job.started&&seriesActive<2&&!el.closest("[hidden]")){
      job.started=true;seriesActive++;
      api("/api/timeline?series="+encodeURIComponent(ref)).then(data=>{
        job.result=Array.isArray(data?.replySeries)?data.replySeries:[];
      }).catch(()=>{job.result=[]}).finally(()=>{seriesActive--;drainSeries()});
    }
  }
}
new ResizeObserver(()=>{if(seriesLoads.size)observeSeries()}).observe(sc);
document.addEventListener("visibilitychange",drainSeries);
// An earlier primary in another section can cut the reply path. Never offer
// disconnected context as part of a series, or claim it from its own anchor.
function replyComponents(entries,main,claimed,source){
  const owners=new Map(),roots=new Map(),groups=new Map();
  for(const [mid,m] of entries){
    if(!main.has(mid)&&claimed.has(source+"/"+mid))continue;
    owners.set(mid,mid);
    for(const part of m.parts||[])owners.set(part.mid,mid);
  }
  for(const [mid,m] of [...entries].sort(([a],[b])=>Number(a)-Number(b))){
    if(!main.has(mid)&&claimed.has(source+"/"+mid))continue;
    const q=m.replyTo;
    const parent=q?.source===source&&!m.forwarded?owners.get(q.mid):null;
    const root=roots.get(parent)||mid;
    roots.set(mid,root);
    if(!groups.has(root))groups.set(root,[]);
    groups.get(root).push(mid);
  }
  return [...groups.values()].filter(group=>group.some(mid=>main.has(mid)));
}
// Keep context as separate reading units. Only primary cards belong to a story,
// a topic count or a page of results. A later page can promote a context card.
function syncReplySeries(){
  if(!["all","selected"].includes(feedMode))return;
  const cards=[...posts.querySelectorAll("article:not(.replyContext)")].filter(el=>!el.closest("[hidden]"));
  const previous=new Map();
  for(const el of posts.querySelectorAll(".replyContext"))previous.set(el.dataset.source+"/"+el.dataset.mid,el);
  const claimed=new Set(feedKeys);
  const series=cards.map(el=>{
    const m=el.message;
    const entries=new Map([[m.mid,m]]);
    const related=Array.isArray(m.replySeries)?m.replySeries.slice(0,5):[];
    for(const item of related){
      if(item?.source===m.source&&item.mid&&!entries.has(item.mid))entries.set(item.mid,item);
    }
    return entries;
  });
  for(let i=0;i<cards.length;i++){
    const first=cards[i],source=first.message.source;
    const entries=series[i],main=new Map([[first.message.mid,first]]);
    // Join only adjacent cards in the same topic or story.
    while(cards[i+1]?.parentElement===first.parentElement&&cards[i+1].message.source===source){
      const next=series[i+1];
      if(![...next.keys()].some(mid=>entries.has(mid))||new Set([...entries.keys(),...next.keys()]).size>32)break;
      const card=cards[++i];
      main.set(card.message.mid,card);
      for(const [mid,item] of next)entries.set(mid,item);
    }
    const rows=[];
    for(const [mid,card] of main)entries.set(mid,card.message);
    for(const component of replyComponents(entries,main,claimed,source)){
      const members=component.map(mid=>{
        if(main.has(mid))return main.get(mid);
        const item=entries.get(mid),key=source+"/"+mid;
        claimed.add(key);
        const old=previous.get(key);
        if(old?.message===item){previous.delete(key);return old}
        return article(item,true);
      });
      for(const card of members)card.topicSeries=members.length>1?members:null;
      rows.push(...members);
    }
    rows.sort((a,b)=>a.message.published-b.message.published||Number(a.dataset.mid)-Number(b.dataset.mid));
    let cursor=first;
    for(const [index,row] of rows.entries()){
      if(row.matches(".replyContext")){
        let edit=row.querySelector(".editTopic");
        if(!edit){edit=button("",()=>chooseTopic(row),"editTopic");row.append(edit)}
        topicButtonLabel(edit,{category:row.message.manualTopic||first.message.category,manualTopic:row.message.manualTopic});
      }
      const connected=!!row.topicSeries&&rows[index-1]?.topicSeries===row.topicSeries;
      row.classList.toggle("replyNext",connected);
      row.classList.toggle("replyContinues",!!row.topicSeries&&rows[index+1]?.topicSeries===row.topicSeries);
      row.classList.toggle("replyDay",connected&&
        new Date(row.message.published*1000).toDateString()!==new Date(rows[index-1].message.published*1000).toDateString());
      if(row!==cursor)first.parentElement.insertBefore(row,cursor);
      cursor=row.nextElementSibling;
    }
  }
  for(const el of previous.values()){
    clearPhotos(el);
    for(const media of el.querySelectorAll("video,audio"))unload(media);
    el.remove();
  }
  queueSeries(cards);
}
function appendTimeline(page,id,first=false){
    applyAccess(page.access);
    posts.querySelectorAll(":scope > .feedEmpty,:scope > .feedEnd,#moreFeed").forEach(el=>el.remove());
    pilotStatus.threshold=page.threshold;
    pilotStatus.queued=page.queued;
    if(first){
      pilotStatus.signal=page.signal;
      pilotStatus.warming=page.warming;
      pilotStatus.retry=!!page.retry;
      ui("warmingFeed")?.remove();
      if(groupTopics()&&(page.warming||(!feedKeys.size&&!page.items.length&&page.retry))){
        const hint=create("p",page.warming?"Проверяем каналы. Новые посты появятся автоматически.":"Загружаем публикации повторно…","feedHint");
        hint.id="warmingFeed";posts.prepend(hint);
      }
      queueFeedCheck(id);
    }else if(page.retry){
      pilotStatus.retry=true;
      queueFeedCheck(id);
    }
    const groups=new Map();
    for(const m of page.items){
      const key=m.source+"/"+m.mid;
      if(feedKeys.has(key))continue;
      feedKeys.add(key);
      const story=m.story||key;
      if(!groups.has(story))groups.set(story,[]);
      groups.get(story).push(m);
    }
    if(groups.size)posts.querySelector(".topicEmpty")?.remove();
    for(const group of groups.values()){
      const block=storyBlock(group);
      if(groupTopics())placeTopic(block,group[0]);
      else posts.append(block);
    }
    syncReplySeries();
    feedCursor=page.next;
    if(first||feedPositions.has(pilotStatus.url))restorePosition();
    if(feedCursor){
      const more=button("Показать ещё",()=>moreTimeline(id));
      more.id="moreFeed";posts.append(more);
      stageNext(id);
    }else if(!feedKeys.size&&(pilotStatus.warming||pilotStatus.retry)){
      // Leave the channel verification notice visible, without claiming the feed is empty.
    }else if(!feedKeys.size){
      const wait=pilotStatus.queued&&["selected","missed"].includes(feedMode);
      pilotEmpty(wait?"Посты в обработке":"Здесь пока нет новых публикаций",
        wait?"Готовые публикации появятся автоматически. Непрочитанные уже доступны в разделе «Все».":"Можно сменить тему или вернуться к списку каналов.",
        wait?"Все непрочитанные":"Открыть Telegram",()=>wait?ui("modes").firstElementChild.click():switchView(false));
    }else posts.append(button("Обновить ленту",()=>switchView(true,true),"feedEnd"));
    schedule();
}
async function moreTimeline(id){
  if(loading||id!==epoch||!feedCursor)return;
  clearTimeout(feedPrefetch);feedPrefetch=0;
  loading=true;
  ui("moreFeed")?.remove();
  try{
    let page,cursor;
    do{
      cursor=feedCursor;
      const url=timelineUrl(cursor),slot=aheadPage;
      aheadPage=null;
      page=null;
      if(slot?.url===url&&slot.until>performance.now())page=await validatePage(await slot.request,id,url);
      if(id!==epoch)return;
      if(!page&&cursor===feedCursor)page=await requestPage(url);
      if(id!==epoch)return;
      // A correction can move the next original ahead of a page already in flight.
    }while(cursor!==feedCursor);
    const anchor=cursor.rewind?[...posts.querySelectorAll("article:not(.replyContext)")].find(card=>
      !card.closest("[hidden]")&&card.getBoundingClientRect().bottom>sc.getBoundingClientRect().top+38):null;
    const y=anchor?.getBoundingClientRect().top;
    appendTimeline(page,id);
    if(anchor?.isConnected)sc.scrollTop+=anchor.getBoundingClientRect().top-y;
  }catch(e){
    if(id===epoch){
      if(e.status===409){
        feedCursor=null;
        posts.append(create("p","Эта версия ленты больше недоступна. Обнови ленту, чтобы продолжить с доступных публикаций.","feedHint"));
      }
      const retry=button(e.status===409?"Обновить ленту":"Повторить загрузку",()=>e.status===409?switchView(true,true):moreTimeline(id));
      retry.id="moreFeed";retry.dataset.retry="1";posts.append(retry);
    }
    throw e;
  }finally{if(id===epoch)loading=false}
}
function statRow(host,title,value){
  const row=create("div",null,"statRow");row.append(create("span",title),create("b",value));host.append(row);
}
function duration(seconds){return Math.floor(seconds/60)+" мин "+seconds%60+" с"}
function dateLabel(value){
  return value?new Date(value*1000).toLocaleString("ru",{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"}):"Ещё не было";
}
function sourceReason(reason,code){
  const descriptions={
    getChat:"Не удалось получить сведения о канале",
    getChatHistory:"Не удалось загрузить историю канала",
    incompleteHistory:"Telegram вернул неполную историю канала",
    getForumTopicHistory:"Не удалось загрузить историю темы",
    getMessage:"Не удалось получить сообщение",
    getMessageProperties:"Не удалось проверить права на сообщение",
    getFullRichMessage:"Не удалось загрузить полную публикацию",
    getSupergroup:"Не удалось проверить доступ к каналу",
    viewMessages:"Не удалось отметить сообщения прочитанными",
    openChat:"Не удалось открыть канал",
    searchChatMessages:"Не удалось выполнить поиск в канале",
    updateNewChat:"Изменились сведения о канале",
    updateSupergroup:"Telegram изменил статус доступа к каналу",
    chatMemberStatusBanned:"Аккаунт заблокирован в канале",
    chatMemberStatusLeft:"Аккаунт больше не подписан на канал",
    chatMemberStatusRestricted:"Права аккаунта в канале ограничены",
    chatMemberStatusCreator:"Telegram указал статус владельца канала",
    restriction_info:"Telegram ограничил доступ к каналу",
    updateChatHasProtectedContent:"В канале изменились настройки защиты контента",
    leaveChat:"Отписка от канала",exclude:"Исключение из ленты",
    unavailable:"Telegram не подтвердил доступ к каналу"
  };
  const description=Object.hasOwn(descriptions,reason)?descriptions[reason]:"Причина неизвестна";
  const method=/^(get|view|open|search|update|leave)[A-Z]/.test(reason)?reason:null;
  return [description,method,Number.isInteger(code)?"Код "+code:null].filter(Boolean).join(" · ");
}
function sourceHistory(box,{sourceHealth:health,rankPaused,samples},settings=false){
  if(rankPaused){
    const saved=samples>0?"Последняя подборка сохранена. ":"";
    const note=create("p",saved+"Персональные оценки новых постов на паузе до завершения проверок.");
    note.setAttribute("role","status");
    box.append(note);
  }
  if(!health?.incidents?.length){
    if(settings)box.append(create("p",health?.incidents?"Сбои доступа пока не зарегистрированы.":"Нет данных о доступности каналов."));
    return;
  }
  const history=create("details",null,"sourceHealth");
  history.append(create("summary","История доступа к каналам ("+health.incidents.length+")"));
  if(health.transient)statRow(history,"Временно недоступны",health.transient);
  if(health.denied)statRow(history,"Доступ закрыт",health.denied);
  if(health.transient||health.denied)statRow(history,"Затронуто оценок",health.affected??"—");
  if(health.adjustments>0)statRow(history,"Правок без оценки",health.adjustments);
  const outcomes={recovered:"Доступ восстановлен",left:"Выход из канала",
    excluded:"Исключён из ленты",revoked:"Доступ отозван"};
  const states={transient:"Временно недоступен",denied:"Доступ закрыт",
    left:outcomes.left,excluded:outcomes.excluded};
  for(const item of health.incidents){
    const row=create("div",null,"sourceIncident");
    const status=outcomes[item.outcome]||states[item.kind]||"Статус неизвестен";
    row.append(create("b",item.name||"Канал без названия"),create("div",status),
      create("p",sourceReason(item.reason,item.code)));
    if(item.lastReason&&(item.lastReason!==item.reason||item.lastCode!==item.code)){
      row.append(create("p","Последнее событие · "+sourceReason(item.lastReason,item.lastCode)));
    }
    const time=item.started?dateLabel(item.started):"—";
    const elapsed=item.duration==null?"—":item.duration<3600?duration(item.duration):
      Math.floor(item.duration/3600)+" ч "+Math.floor(item.duration%3600/60)+" мин";
    statRow(row,"Начало",time);
    statRow(row,"Длительность",elapsed);
    statRow(row,"Повторов",item.retries??"—");
    statRow(row,"Затронуто оценок",item.affected??"—");
    history.append(row);
  }
  box.append(history);
}
async function showSourceHealth(){
  const id=dialog("Доступность каналов",()=>{
    ui("appearance").click();
    ui("openSourceHealth").focus();
  });
  const box=create("div",null,"pilotBody sourceHealthBody");
  const note=create("p","Загружаем данные…");
  note.setAttribute("role","status");
  box.append(note);
  pickerBody.append(box);
  try{
    const data=await api("/api/settings/source-health");
    if(id!==dialogRun||!picker.open)return;
    const head=create("div",null,"budgetLine");
    head.append(create("b","Примеров в модели · "+(data.samples??"—")),button("Обновить",showSourceHealth,"budgetReload"));
    box.replaceChildren(head);
    sourceHistory(box,data,true);
  }catch(e){
    if(id!==dialogRun||!picker.open)return;
    if(e.status===401)return error(e);
    note.textContent="Не удалось загрузить данные.";
    box.append(button("Обновить данные",showSourceHealth,"budgetReload"));
  }
}
ui("pilotReport").onclick=async()=>{
  flushActivity();
  const id=dialog("Статистика ленты");
  const box=create("div",null,"pilotBody");pickerBody.append(box);
  try{
    const s=await api("/api/pilot");
    if(id!==dialogRun||!picker.open)return;
    const online=Date.now()/1000-s.heartbeat<150;
    const states={running:"Идёт расчёт",deferred:"Ожидает GPU",failed:"Сбой расчёта",ready:"На связи",idle:"На связи",waiting:"Ожидает запуска"};
    const good=s.ratings.like||0,negative=(s.ratings.topic||0)+(s.ratings.dislike||0)+(s.ratings.style||0);
    box.append(create("h3","Обучение"));
    sourceHistory(box,s);
    statRow(box,"Каналов на разборе",s.sources);
    statRow(box,"Интересно / неинтересно",good+" / "+negative);
    statRow(box,"Уже видел",s.ratings.repeat||0);
    statRow(box,"Отмечено как реклама",s.ratings.ad||0);
    statRow(box,"Примеров на ПК",s.samples);
    statRow(box,"Домашний ПК",online?states[s.state]:"Нет связи");
    statRow(box,"Последний расчёт",dateLabel(s.completed));
    const run=button(s.requested?"Расчёт запрошен":"Запустить расчёт",async()=>{
      run.disabled=true;
      try{
        await api("/api/pilot/run",{});run.textContent="Расчёт запрошен";
      }catch(e){run.disabled=false;warn(e)}
    },"primary");
    run.disabled=!!s.requested||!s.sources||(online&&s.state==="running");
    box.append(run,create("h3","Непрочитанные"));
    statRow(box,"В подборке",s.counts.selected||0);
    statRow(box,"Ниже порога",s.counts.missed||0);
    statRow(box,"Возможная реклама",s.counts.ads||0);
    statRow(box,"Ждут пересчёта",s.queued);
    statRow(box,"Сборных событий",s.groups);
    statRow(box,"Разделено вручную",s.split);
    const threshold=create("input");threshold.type="range";threshold.min=5;threshold.max=95;threshold.step=1;
    threshold.value=Math.round(s.threshold*100);threshold.setAttribute("aria-label","Порог интереса");
    const save=button("Применить",async()=>{
      await api("/api/pilot/threshold?value="+Number(threshold.value)/100,{});
      picker.close();await switchView(true,true);
    });
    const line=create("div",null,"cutoff"),label=create("span");
    threshold.oninput=()=>{label.textContent="Порог "+(threshold.value/100).toFixed(2);save.disabled=Number(threshold.value)/100===s.threshold};
    threshold.oninput();line.append(label,threshold,save);box.append(line);
    box.append(create("h3","Сверка по дням · UTC"),create("small","Первый прогноз до оценки. Полнота и точность доступны после проверки всех публикаций за день."));
    if(!s.days.length)box.append(create("p","Пока нет проверенных прогнозов."));
    for(const d of s.days){
      const day=create("details");
      day.append(create("summary",d.day+" · проверено "+d.reviewed+" из "+d.total));
      statRow(day,"Прошло порог",d.selected);
      statRow(day,"Полезных найдено",d.hits);
      statRow(day,"Известных пропусков",d.misses);
      const ratio=n=>n&&d.reviewed===d.total?Math.round(100*d.hits/n)+"%":"—";
      statRow(day,"Полнота",ratio(d.hits+d.misses));
      statRow(day,"Точность",ratio(d.checked_selected));
      box.append(day);
    }
    if(s.time?.length){
      box.append(create("h3","Активное чтение"),create("small","До 30 секунд после действия в активном окне. В Telegram учитываются только каналы на разборе."));
      const names={all:"Все",selected:"Подборка",missed:"Отсеянные",review:"Сверка",telegram:"Telegram",saved:"Закладки"};
      for(const row of s.time)statRow(box,row.day+" · "+names[row.mode],duration(row.seconds));
    }
    const details=create("details");details.append(create("summary","Модель и нагрузка"));
    statRow(details,"Версия",s.model||"Ещё нет профиля");
    statRow(details,"Время",s.elapsed!=null?s.elapsed+" с":"—");
    statRow(details,"Пик VRAM",s.peak?s.peak+" МиБ":"—");
    statRow(details,"Связь с ПК",dateLabel(s.heartbeat));
    for(const r of s.runs||[]){
      statRow(details,dateLabel(r.completed),r.selected+" из "+r.total+" · "+r.elapsed+" с");
    }
    box.append(details);
    if(s.intake?.length){
      const intake=create("details");intake.append(create("summary","Собрано / прочитано в Telegram до расчёта"));
      for(const row of s.intake)statRow(intake,row.day,row.received+" / "+row.read_before);
      box.append(intake);
    }
  }catch(e){if(id===dialogRun)warn(e)}
};
boot().catch(error);
