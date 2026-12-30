// Synthetic first and repeat passes. Run with Playwright and Chrome from the repo root.
const {chromium}=require("playwright"),assert=require("node:assert/strict");
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function check(browser,avatars){
  const p=await browser.newPage({viewport:{width:390,height:800},isMobile:true,hasTouch:true});
  const now=Math.floor(Date.now()/1000),errors=[],calls=[];
  p.on("pageerror",e=>errors.push(e.message));
  const chats=Array.from({length:720},(_,i)=>({
    id:String(10+i),name:"Канал "+i,date:now-i*600,preview:"Новые сообщения в обсуждении",
    channel:true,avatar:avatars?"face":null,unread:i%5
  }));
  const folders=Object.fromEntries(Array.from({length:30},(_,i)=>[i+1,"Папка "+(i+1)]));
  await p.route("**/*",async route=>{
    const path=new URL(route.request().url()).pathname;
    const send=opts=>route.fulfill(opts).catch(()=>{});
    if(["/","/reader.js","/reader.css","/access.js","/access.css","/favicon.svg","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    if(path.startsWith("/media/avatar/")){
      calls.push(path);await sleep(12);
      return send({path:"news_hub/web/favicon.svg"});
    }
    if(path.startsWith("/api/preview/"))calls.push(path);
    const json={"/session":{session:"fake"},"/api/auth":{state:"ready",sources:0,connection:"Ready"},
      "/api/chats":{chats,folders,counts:{},total:0}};
    return send({json:json[path]||{}});
  });
  await p.goto("http://127.0.0.1:18902/#ticket=test");
  await p.waitForSelector("#chats button");
  await sleep(650);
  // Measure bounded work rather than a machine-specific duration. Warmup and avatar
  // ranking must not synchronously query the geometry of every mounted row.
  await p.evaluate(()=>{
    const chats=document.getElementById("chats"),rect=Element.prototype.getBoundingClientRect;
    const work=window.scrollWork={rowRects:0,largestBatch:0};
    Element.prototype.getBoundingClientRect=function(){
      if(this!==chats&&chats.contains(this))work.rowRects++;
      return rect.call(this);
    };
    new MutationObserver(records=>{
      for(const record of records)work.largestBatch=Math.max(work.largestBatch,record.addedNodes.length);
    }).observe(chats,{childList:true});
  });
  const session=await p.context().newCDPSession(p);
  await session.send("Emulation.setCPUThrottlingRate",{rate:4});
  for(const id of ["folders","chats"]){
    for(const pass of ["first","repeat"]){
      const before=calls.length;
      const stats=await p.evaluate(async ({id,count})=>{
        const node=document.getElementById(id),vertical=id==="chats";
        const prop=vertical?"scrollTop":"scrollLeft";
        const target=vertical?count*66-node.clientHeight:node.scrollWidth-node.clientWidth;
        const frame=()=>new Promise(resolve=>requestAnimationFrame(resolve));
        const deltas=[];
        let previous=await frame();
        for(let i=1;i<=180;i++){
          node[prop]=Math.round(target*i/180);
          const time=await frame();
          deltas.push(time-previous);previous=time;
        }
        const reached=node[prop]>=target-2;
        node[prop]=0;
        deltas.sort((a,b)=>a-b);
        return {reached,p95:deltas[170].toFixed(1),max:deltas.at(-1).toFixed(1),
          over32:deltas.filter(n=>n>32).length,over50:deltas.filter(n=>n>50).length};
      },{id,count:chats.length});
      await sleep(650);
      const requests=calls.slice(before);
      console.log({avatars,id,pass,...stats,photos:requests.filter(s=>s.startsWith("/media/")).length,
        previews:requests.filter(s=>s.startsWith("/api/preview/")).length});
      assert(stats.reached);
    }
  }
  const work=await p.evaluate(()=>window.scrollWork);
  console.log({avatars,...work});
  assert(work.largestBatch>0&&work.largestBatch<=12,"append no more than 12 rows per batch");
  assert.equal(work.rowRects,0,"use the observer's bounds instead of measuring each row");
  assert.deepEqual(errors,[]);
  await p.close();
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{for(const avatars of [false,true])await check(browser,avatars)}
  finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
