// Purely local tablet fixture. Exercises a cold restart and a revoked prefetched page.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
async function run(browser){
  const page=await browser.newPage({viewport:{width:1024,height:768},hasTouch:true});
  page.setDefaultTimeout(6800);
  const errors=[],requests=[],marks=[],seen=new Set();
  page.on("pageerror",e=>errors.push(e.message));
  let phase=0;
  const key=i=>String(i).padStart(16,"0");
  const post=i=>({source:"11",mid:String(i),feedKey:key(i),name:"Канал",published:1700000000+i,
    kind:"messageText",revision:1,score:.7,category:"tech",body:"Пост "+i+" "+(i===1?"Коротко":"Длинное сообщение. ".repeat(330))});
  await page.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname,q=url.searchParams;
    const send=options=>route.fulfill(options).catch(()=>{});
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(path==="/api/decision"){
      const body=req.postDataJSON();marks.push(body);
      if(body.label==="seen")seen.add(Number(body.mid));
    }
    if(path.startsWith("/api/visible"))errors.push("chat read");
    if(path==="/api/timeline"){
      const reqInfo=Object.fromEntries(q);
      requests.push(reqInfo);
      if(q.has("check")&&!q.has("prefetch"))phase=1;
      const base={sources:2,threshold:.5,queued:212,signal:phase?"ready":"cold",warming:phase===0};
      if(q.has("check"))return send({json:{...base,pageStamp:q.get("cursor")?"revoked":"A"}});
      if(!phase)return send({json:{...base,items:[],topicCounts:{}}});
      const next=!!q.get("cursor"),skip=q.get("omit")||"";
      const ids=next?[q.has("prefetch")?5:6]:[1,2,3,4];
      const items=ids.filter(i=>!seen.has(i)&&!skip.includes(key(i))).map(post);
      return send({json:{...base,items,pageStamp:"A",topicCounts:{tech:items.length},next:next?null:"cursor2"}});
    }
    return send({json:{
      "/session":{session:"demo"},
      "/api/auth":{state:"ready",connection:"Ready",sources:2},
      "/api/chats":{folders:{},counts:{},total:1,chats:[{id:"11",name:"Канал",channel:true,active:true}]}
    }[path]||{sources:2}});
  });
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  await page.locator("#news").click();
  const card=n=>page.locator('#posts article[data-mid="'+n+'"]');
  await page.locator("#warmingFeed").waitFor();
  assert.equal(requests[0].batch,"4");
  assert.equal(marks.length,0);
  await card(1).waitFor().catch(async e=>{
    console.error({requests,errors},await page.evaluate(()=>[document.hasFocus(),document.hidden,canRead(),pilotStatus,epoch,loading,sourceVersion,feedCheckTimer,posts.innerText.slice(0,75)]));
    throw e;
  });
  assert.ok(requests.some(x=>x.check&&!x.prefetch));
  assert.ok(requests.some(x=>x.omit===""&&x.batch==="4"));
  await page.evaluate(async()=>{
    const sc=document.getElementById("scroll");
    for(let i=0;i<20;i++){
      sc.scrollTop=i;
      await new Promise(resolve=>setTimeout(resolve,25));
    }
  });
  assert.deepEqual([...seen],[1]);
  assert.ok(requests.some(x=>x.cursor==="cursor2"&&x.batch==="12"&&x.prefetch));
  assert.equal(await card(5).count(),0);
  await card(2).evaluate(el=>el.scrollIntoView({block:"end"}));
  await page.waitForTimeout(450);
  assert.deepEqual([...seen],[1,2]);
  await card(1).evaluate(el=>el.scrollIntoView({block:"start"}));
  await page.waitForTimeout(410);
  assert.equal(marks.length,2);
  await page.locator("#moreFeed").click();
  await card(6).waitFor();
  assert.ok(requests.some(x=>x.cursor&&x.check));
  assert.equal(await card(5).count(),0);
  await page.locator("#reloadFeed").click();
  await card(3).waitFor();
  assert.equal(await card(1).count(),0);
  assert.equal(await card(2).count(),0);
  assert.ok(marks.every(m=>m.label==="seen"&&m.source==="11"&&m.mid!=="5"));
  assert.deepEqual(errors,[]);
  console.log("Cold recovery, scrolling reads, refresh, prefetch revalidation OK");
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{await run(browser)}finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
