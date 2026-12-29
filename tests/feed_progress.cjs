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
    kind:"messageText",revision:1,menuStamp:key(i).repeat(4),score:.7,
    category:voteScenario&&i===1?"politics":"tech",
    ad:voteScenario&&i===4,body:"Пост "+i+" "+(i===1||i===4?"Коротко":"Длинное сообщение. ".repeat(330))});
  await page.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname,q=url.searchParams;
    const send=options=>route.fulfill(options).catch(()=>{});
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(path==="/api/decision"){
      const body=req.postDataJSON();marks.push(body);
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
    await first.locator(".votes button").first().waitFor();
    await first.evaluate(el=>{
      el.querySelector(".votes button").click();
      document.getElementById("scroll").scrollTop=el.offsetHeight+400;
    });
    await page.waitForTimeout(420);
    assert.deepEqual(marks.filter(m=>m.mid==="1").map(m=>m.label),["like"]);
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
  assert.ok(marks.every(m=>m.revision===1&&m.stamp===post(m.mid).menuStamp));
  assert.deepEqual(errors,[]);
  console.log("Cold recovery, scrolling reads, refresh, prefetch revalidation OK");
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{await run(browser);await run(browser,true)}finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
