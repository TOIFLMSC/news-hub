// Run from the repository root with Playwright and Chrome. All requests stay in this fixture.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));

async function test(browser,width){
  const page=await browser.newPage({viewport:{width,height:800}});
  page.setDefaultTimeout(3400);
  const errors=[],calls=[];
  let sources=0,preview="Вчера",paused=false,avatarFails=true,readRevision=1;
  let mid="42",paginate=false,failedNext=false;
  page.on("pageerror",e=>errors.push(e.message));
  const item={source:"10",mid:"21",name:"Канал",kind:"messageText",body:"Тест",published:1713330300,score:0.8,story:"one",category:"tech"};
  await page.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname;
    const send=options=>route.fulfill(options).catch(()=>{});
    if(["/","/reader.js","/reader.css","/favicon.svg","/access.js","/access.css","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(path.startsWith("/media/")){
      if(path.includes("/11/")&&avatarFails){
        avatarFails=false;
        return send({status:503,body:""});
      }
      return send({path:"news_hub/web/favicon.svg"});
    }
    calls.push(path);
    let json={};
    if(path==="/session")json={session:"mock"};
    if(path==="/api/auth")json={state:"ready",connection:"Ready",sources};
    if(path==="/api/pilot"||path==="/api/status"){
      json={sources,threshold:0.5,queued:0};await sleep(140);
    }
    if(path==="/api/chats"){
      json={total:sources,readRevision,feedRevision:readRevision,counts:{main:1},folders:{2:"Работа"},chats:Array.from({length:86},(_,i)=>({
        id:String(10+i),avatar:"face",name:"Канал "+i,channel:true,active:!!sources&&i===0,preview:i===1?preview:"Текст",unread:i===1?1:0
      }))};await sleep(100);
    }
    if(path==="/api/unread"){
      await sleep(60);
      const changed=Number(url.searchParams.get("after"))!==readRevision;
      json=changed?{readRevision,feedRevision:readRevision,counts:{main:2},changed:{"999":3}}:{readRevision,changed:{}};
    }
    if(path==="/api/open/0")await sleep(140);
    if(path==="/api/open/10")json={messages:[item],boundary:"0"};
    if(path.startsWith("/api/history"))json={messages:[]};
    if(path==="/api/decision"){
      await sleep(100);
      if(req.postDataJSON().label==="like")sources=1;
      json={sources,queued:0};
    }
    if(path==="/api/exclude"){sources=0;json={sources,queued:0}}
    if(path==="/api/timeline"){
      const second=!!url.searchParams.get("cursor");
      if(second&&!failedNext){
        failedNext=true;return send({status:503,json:{}});
      }
      json={items:sources?[{...item,mid:second?"44":mid,body:paginate?"Текст ".repeat(1000):"Публикация "+url.searchParams.get("category")}]:[],
        threshold:.5,next:paginate&&!second?"second":null,sources,queued:0};
      await sleep(paused?650:140);
    }
    return send({json});
  });
  const click=selector=>page.locator(selector).first().click();
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  await page.waitForSelector('#chats img.loaded');
  await page.evaluate(()=>{
    const chats=document.querySelector("#chats");
    window.first=chats.firstElementChild;
    window.face=first.querySelector("img");
    window.badge=document.querySelector('[data-folder="main"] .folderCount').firstChild;
    window.flashes=0;
    new MutationObserver(()=>{if(document.querySelector('#posts').textContent.includes("Собираем"))flashes++})
      .observe(document.querySelector('#posts'),{childList:true,subtree:true});
  });
  const start=Date.now();
  const firstFrame=await page.evaluate(()=>{
    document.querySelector('#news').click();
    return document.querySelector("#posts").textContent.includes("Выбери первый канал");
  });
  await page.waitForSelector(".feedEmpty");
  const firstMs=Date.now()-start;
  preview="Сейчас";
  await click("#tg");await sleep(440);
  const result=await page.evaluate(()=>({
    flashes,rows:first===document.querySelector("#chats button"),avatar:face===document.querySelector("#chats img.loaded"),
    counter:badge===document.querySelector('[data-folder="main"] .folderCount').firstChild
  }));
  console.log({width,firstFrame,firstMs,...result});
  assert.deepEqual({firstFrame,...result},{firstFrame:true,flashes:0,rows:true,avatar:true,counter:true});
  assert.match(await page.locator('[data-cid="11"]').innerText(),/Сейчас/);
  await page.waitForSelector('[data-cid="11"] img.loaded');
  assert.equal(calls.filter(p=>p==="/api/timeline").length,0);
  assert.equal(calls.filter(p=>p==="/api/pilot").length,0);
  await click('[data-cid="10"]');await page.waitForSelector('#posts .votes');
  await click("#tg");
  assert.equal(await page.locator("#posts article").count(),1);
  await click(".votes button");await click("#news");
  await page.waitForSelector('#posts [data-mid="42"]');
  assert.equal(await page.locator(".feedEmpty").count(),0);
  await click("#tg");await sleep(520);
  const count=calls.filter(p=>p==="/api/timeline").length;
  assert(await page.evaluate(()=>{document.querySelector("#news").click();return !!document.querySelector('#posts [data-mid="42"]')}));
  assert.equal(calls.filter(p=>p==="/api/timeline").length,count);
  await click("#tg");await sleep(360);
  readRevision++;mid="43";paginate=true;
  await page.waitForFunction(()=>document.querySelector('[data-folder="main"] .folderCount').textContent==="2");
  await page.evaluate(()=>document.querySelector("#news").click());
  await page.waitForSelector('#posts [data-mid="43"]');
  assert.equal(await page.locator('#posts [data-mid="42"]').count(),0);
  await click("#moreFeed");
  await page.getByText("Повторить загрузку",{exact:true}).waitFor();
  await click("#moreFeed");
  await page.waitForSelector('#posts [data-mid="44"]');
  assert.equal(await page.locator("#posts article").count(),2);
  paginate=false;mid="42";
  paused=true;
  const rail=await page.locator("#topicRail").isVisible();
  if(!rail)await click("#orderTopics");
  await click((rail?"#priorityList":".prioritySheet")+' [data-section="economy"] .topicJump');
  await click("#tg");await click('[data-cid="10"]');
  await page.waitForSelector('#posts [data-mid="21"]');
  await sleep(720);
  assert.equal(await page.locator('#posts [data-mid="42"]').count(),0);
  assert.equal(await page.locator('#posts [data-mid="21"]').count(),1);
  await click("#toggle");
  await click("#news");
  await page.getByText("Выбери первый канал",{exact:true}).waitFor();
  assert.deepEqual(errors,[]);
  await page.close();
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{for(const width of [1280,375])await test(browser,width)}
  finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
