// Purely local tablet fixture. Exercises a cold restart and a revoked prefetched page.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
async function run(browser,voteScenario=false){
  const page=await browser.newPage({viewport:{width:1024,height:768},hasTouch:true});
  page.setDefaultTimeout(6800);
  const errors=[],requests=[],marks=[],seen=new Set();
  page.on("pageerror",e=>errors.push(e.message));
  let phase=voteScenario?1:0,failView=voteScenario;
  const key=i=>String(i).padStart(16,"0");
  const post=i=>({source:"11",mid:String(i),feedKey:key(i),name:"Канал",published:1700000000+i,
    kind:"messageText",revision:1,menuStamp:key(i).repeat(4),score:.7,proof:key(i).repeat(4),picked:true,
    category:voteScenario&&i===1?"politics":"tech",
    ad:voteScenario&&i===4,body:"Пост "+i+" "+(i===1||i===4?"Коротко":"Длинное сообщение. ".repeat(330))});
  await page.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname,q=url.searchParams;
    const send=options=>route.fulfill(options).catch(()=>{});
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(path==="/api/decision"){
      const body=req.postDataJSON();
      if(body.label==="exposed")return send({json:{sources:2}});
      marks.push(body);
      if(body.label==="seen"&&body.mid==="1"&&failView){
        failView=false;
        return send({status:503,json:{}});
      }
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
      const topicCounts=voteScenario?{politics:1,tech:3}:{tech:items.length};
      return send({json:{...base,items,pageStamp:"A",topicCounts,next:next||voteScenario?null:"cursor2"}});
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
  if(voteScenario){
    const first=card(1),views=()=>marks.filter(m=>m.mid==="1"&&m.label==="seen");
    await first.locator(".up").waitFor();
    await page.waitForTimeout(500);
    assert.deepEqual(marks,[]);
    await first.evaluate(el=>{
      el.querySelector(".up").click();
      document.getElementById("scroll").scrollTop=el.offsetHeight+400;
    });
    await page.waitForTimeout(420);
    assert.deepEqual(marks.filter(m=>m.mid==="1").map(m=>m.label),["like"]);
    assert.equal(marks[0].revision,1);
    assert.equal(marks[0].stamp,post(1).menuStamp);
    assert.equal(await page.evaluate(()=>topicCounts.politics),0);
    await first.evaluate(el=>el.scrollIntoView({block:"start",behavior:"instant"}));
    await page.waitForTimeout(450);
    assert.equal(views().length,1);
    assert.equal(views()[0].stamp,post(1).menuStamp);
    assert.equal(await page.evaluate(()=>topicCounts.politics),0);
    await page.waitForTimeout(4450);
    assert.equal(views().length,2);
    await card(4).evaluate(el=>el.scrollIntoView({block:"end",behavior:"instant"}));
    await page.waitForTimeout(420);
    assert.equal(marks.some(m=>m.mid==="4"),false);
    await first.evaluate(el=>el.scrollIntoView({block:"start",behavior:"instant"}));
    await page.waitForTimeout(420);
    assert.equal(views().length,2);
    assert.equal(await page.evaluate(()=>topicCounts.politics),0);
    assert.equal(await page.evaluate(()=>topicCounts.tech),3-[...seen].filter(n=>n!==1).length);
    assert.deepEqual(errors,[]);
    await page.close();
    console.log("Early vote, short exposure, stamped retry, repeat view and ad exclusion OK");
    return;
  }
  await page.locator("#warmingFeed").waitFor();
  assert.equal(requests[0].batch,"4");
  assert.equal(marks.length,0);
  await card(1).waitFor().catch(async e=>{
    console.error({requests,errors},await page.evaluate(()=>[document.hasFocus(),document.hidden,canRead(),pilotStatus,epoch,loading,sourceVersion,feedCheckTimer,posts.innerText.slice(0,75)]));
    throw e;
  });
  assert.ok(requests.some(x=>x.check&&!x.prefetch));
  assert.ok(requests.some(x=>x.omit===""&&x.batch==="4"));
  await page.waitForTimeout(500);
  assert.equal(marks.length,0);
  await page.locator("#feedNotice .primary").click();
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
  assert.ok(marks.every(m=>m.mode==="all"&&m.proof&&m.revision===1&&m.stamp===post(m.mid).menuStamp));
  assert.deepEqual(errors,[]);
  console.log("Cold recovery, scrolling reads, refresh, prefetch revalidation OK");
}
async function continuity(browser){
  const page=await browser.newPage({viewport:{width:1000,height:700}});
  page.setDefaultTimeout(5000);
  const errors=[],votes=[],access={epoch:"demo",sources:["11","22"],removed:[]};
  const items=[["11",1],["11",2],["11",3],["22",2],["22",3]].map(([source,n])=>({
    source,mid:String(n),name:"Канал "+source,published:1700000000+n,
    feedKey:(source+n).padStart(16,"0"),menuStamp:(source+n).padStart(64,"0"),
    revision:n,category:"tech",proof:(source+n).padStart(64,"0"),kind:"messageText",body:"Пост "+n+" "+"Текст. ".repeat(600)
  }));
  page.on("pageerror",e=>errors.push(e.message));
  let boundary=0,signal=1,fail=true,failNext=true,threshold=.5,split=false;
  let delayedLike=null;
  await page.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname,q=url.searchParams;
    const send=options=>route.fulfill(options).catch(()=>{});
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(path==="/api/decision"){
      const vote=req.postDataJSON();
      if(vote.label==="exposed")return send({json:{sources:2}});
      votes.push(vote);
      const target=items.find(m=>m.mid===vote.mid&&m.source===vote.source);
      if(target&&vote.label!=="seen"&&vote.label!=="like")target.label=vote.label==="remove"?null:vote.label;
      if(vote.label==="like"&&vote.source==="22"&&delayedLike){
        if(!delayedLike.started){
          delayedLike.started=true;
          return send({status:503,json:{}});
        }
        const status=await new Promise(resolve=>delayedLike.resume=resolve);
        return send({status,json:{sources:2}});
      }
      if(vote.label==="like"&&vote.source==="11"&&vote.mid==="2"){
        if(fail){fail=false;return send({status:503,json:{}})}
        boundary=2;access.through={"11":"2"};signal++;
      }
    }
    if(path==="/api/pilot/threshold")threshold=Number(q.get("value"));
    if(path==="/api/pilot/split")split=!q.has("undo");
    if(path==="/api/timeline"){
      const base={sources:2,threshold,signal:String(signal),access,topicCounts:{tech:5-boundary}};
      if(q.has("check"))return send({json:base});
      if(q.has("cursor")&&q.get("cursor")){
        if(q.has("prefetch"))return send({status:503,json:{}});
        if(failNext){failNext=false;return send({status:503,json:{}})}
        return send({json:{...base,items:[items[4]]}});
      }
      const visible=items.filter(m=>access.sources.includes(m.source)&&
        !access.removed.includes(m.source+"/"+m.mid)&&
        !(m.source==="11"&&Number(m.mid)<=boundary)&&!(q.get("omit")||"").includes(m.feedKey));
      if(threshold>.5&&!split)visible.forEach(m=>m.story="together");
      const next=threshold===.5&&visible.includes(items[4])?"next":null;
      return send({json:{...base,items:next?visible.slice(0,-1):visible,next}});
    }
    return send({json:{
      "/session":{session:"demo"},
      "/api/auth":{state:"ready",connection:"Ready",sources:2},
      "/api/pilot":{threshold,sources:2,counts:{},ratings:{},days:[]},
      "/api/chats":{folders:{},counts:{},total:2,chats:access.sources.map(id=>({id,name:"Канал "+id,channel:true,active:true}))},
      "/api/open/22":{messages:[items[3],items[4]],boundary:"0"},
      "/api/history/22":{messages:[]}
    }[path]||{sources:2}});
  });
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  const click=selector=>page.locator(selector).first().click();
  const card=(source,mid)=>page.locator('#posts article[data-source="'+source+'"][data-mid="'+mid+'"]');
  await click("#news");
  await card(11,2).evaluate(el=>{
    el.querySelector(".up").click();
    el.scrollIntoView({block:"start",behavior:"instant"});
  });
  await page.waitForFunction(()=>document.querySelector("#toast").textContent.includes("Повторить"));
  await click("#toast button");
  await page.waitForFunction(()=>!pendingWrites.size);
  assert.equal(votes[0].actionId,votes[1].actionId);
  const scroll=await page.evaluate(()=>sc.scrollTop);
  assert(scroll>0);
  await click("#tg");
  await click('[data-cid="22"]');
  await card(22,2).waitFor();
  await page.evaluate(()=>window.dispatchEvent(new Event("online")));
  await page.waitForFunction(()=>!pendingWrites.size);
  assert.equal(boundary,2);
  await click("#news");
  await card(11,3).waitFor();
  assert.equal(await card(11,1).count(),0);
  assert.equal(await card(11,2).count(),0);
  assert.equal(await card(22,2).count(),1);
  assert.ok(scroll>0);
  await page.waitForFunction(()=>topicCounts.tech===3&&!loading);
  await card(22,2).evaluate(el=>el.scrollIntoView({block:"start",behavior:"instant"}));
  const restored=await page.evaluate(()=>sc.scrollTop);
  assert.ok(restored>0);
  await click("#tg");
  await click("#news");
  await card(22,2).waitFor();
  assert.equal(await page.evaluate(()=>sc.scrollTop),restored);
  await page.locator("#moreFeed").evaluate(b=>b.click());
  await page.locator("#moreFeed[data-retry]").waitFor();
  await click("#tg");
  await click("#news");
  await page.locator("#moreFeed").evaluate(b=>b.click());
  await card(22,3).waitFor();
  assert.equal(await page.evaluate(()=>topicCounts.tech),3);
  assert.equal(votes.filter(v=>v.label==="like").length,2);
  assert.equal(votes[0].stamp,items[1].menuStamp);
  for(const [mid,status] of [[2,503],[3,200]]){
    delayedLike={};
    const target=card(22,mid),key="22/"+mid+"/vote";
    await target.locator(".up").evaluate(b=>b.click());
    await page.waitForFunction(k=>retries.has(k),key);
    const started=page.waitForRequest(req=>req.url().endsWith("/api/decision")&&req.postDataJSON().label==="like");
    await page.evaluate(()=>window.dispatchEvent(new Event("online")));
    await started;
    await target.locator(".down").evaluate(b=>b.click());
    await target.locator(".down.chosen").waitFor();
    delayedLike.resume(status);
    await page.waitForFunction(()=>!pendingWrites.size);
    assert.equal(await page.evaluate(k=>retries.has(k),key),false);
    assert.equal(await target.evaluate(el=>el.message.label),"dislike");
    delayedLike=null;
  }
  assert.equal(votes.filter(v=>v.source==="22"&&v.label==="like").length,4);
  for(const [mid,status,remove] of [[2,503,false],[3,200,false],[2,503,true],[3,200,true]]){
    delayedLike={started:true};
    const target=card(22,mid),key="22/"+mid+"/vote";
    await target.locator(".up").waitFor();
    const started=page.waitForRequest(req=>req.url().endsWith("/api/decision")&&req.postDataJSON().label==="like");
    await target.locator(".up").evaluate(b=>b.click());
    await started;
    await click("#tg");
    await click('[data-cid="22"]');
    await target.locator(".down").waitFor();
    if(await target.locator(".down.chosen").count()){
      await target.locator(".down").evaluate(b=>b.click());
      await target.locator(".down.chosen").waitFor({state:"detached"});
    }
    await target.locator(".down").evaluate(b=>b.click());
    await target.locator(".down.chosen").waitFor();
    if(remove){
      await target.locator(".down.chosen").evaluate(b=>b.click());
      await page.waitForFunction(n=>document.querySelector('article[data-mid="'+n+'"]')?.message.label===null,mid);
    }
    delayedLike.resume(status);
    await page.waitForFunction(()=>!pendingWrites.size);
    assert.equal(await page.evaluate(k=>retries.has(k),key),false);
    delayedLike=null;
    await click("#news");
    await card(11,3).waitFor();
    if(await page.locator("#moreFeed").count())await page.locator("#moreFeed").evaluate(b=>b.click());
    await target.waitFor();
    assert.equal(await target.evaluate(el=>el.message.label),remove?null:"dislike");
  }
  assert.equal(votes.filter(v=>v.source==="22"&&v.label==="like").length,8);
  await click("#savedPosts");
  await card(11,3).locator(".up").click();
  await page.waitForFunction(()=>!pendingWrites.size);
  assert.equal(votes.at(-1).label,"like");
  assert.equal(votes.at(-1).stamp,items[2].menuStamp);
  assert.equal(votes.at(-1).mode,"saved");
  await click("#savedPosts");
  await card(11,3).waitFor();
  assert.equal(await card(11,2).count(),0);
  await click("#reloadFeed");
  await card(11,3).waitFor();
  assert.equal(await card(11,1).count(),0);
  assert.equal(await card(11,2).count(),0);
  assert.equal(await card(22,2).count(),1);
  await page.evaluate(()=>ui("pilotReport").click());
  const slider=page.locator(".cutoff input");
  await slider.evaluate(el=>{el.value=80;el.oninput()});
  await click(".cutoff button");
  await page.locator(".storyHeading").waitFor();
  await click(".storyHeading button");
  await click("#toast button");
  await page.locator(".storyHeading").waitFor();
  await click("#tg");
  access.removed.push("11/3");
  access.sources=["11"];
  signal++;
  await click("#news");
  await page.waitForFunction(()=>!document.querySelector("#posts article"));
  assert.deepEqual(errors,[]);
  await page.close();
  console.log("Quick like, offline retry, Telegram switch, scroll, late vote, refresh, removal OK");
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{await continuity(browser);await run(browser);await run(browser,true)}finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
