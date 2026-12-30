// Synthetic Telegram responses only. Run with Playwright and Chrome from the repo root.
const {chromium}=require("playwright"),assert=require("node:assert/strict");
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function test(browser,width){
 const p=await browser.newPage({viewport:{width,height:800},hasTouch:width<=760});
 p.setDefaultTimeout(4000);
 const calls=[],errors=[],times=[];
 let read=false,revision=1;
 const row=(id,kind)=>({id:String(id),name:"Источник "+id,[kind]:true,date:1000,
   lastMid:id===11?"58":"0",unread:read&&id===11?0:5});
 const item=n=>({source:"11",mid:String(n),kind:"messageText",body:"Сообщение "+n+" пример текста ".repeat(16),published:1700000000+n});
 const graph={kind:"media",mediaKind:"messagePhoto",media:{mime:"image/jpeg",width:1280,height:1080}};
 const rich={...item(51),kind:"messageRichMessage",body:"Призы\nУсловия",blocks:[
   {body:"Призы",kind:"heading",level:2},
   {body:"Условия",entities:[{offset:0,length:7,type:{"@type":"textEntityTypeTextUrl",url:"https://example.org/"}}]},
   {kind:"button",body:"Участвовать",url:"https://example.org/entry"},
   {kind:"button",body:"Ошибка",url:"javascript:alert(1)"},
   graph,{kind:"mediaCaption",body:"Рисунок 1"},
   {kind:"quote"},{body:"Первая\nВторая\nТретья\nЧетвёртая"},{kind:"end"},
   {kind:"list"},{kind:"item",label:"•"},{body:"Проверка",entities:[
     {offset:0,length:8,type:{"@type":"textEntityTypeBold"}}]},{kind:"end"},{kind:"end"},
   {kind:"table",caption:{body:"Значения"},cells:[[{header:true,cols:10,body:"Год"}],
     Array.from({length:10},(_,i)=>({body:String(i)}))]},
   {kind:"details",body:"Развернуть"},graph,{kind:"end"}]};
 let complete=false;
 const batch=()=>({boundary:"50",messages:Array.from({length:16},(_,i)=>i===8?
   (complete?rich:{...rich,body:"",partial:true,blocks:[]}):item(i+43))});
 p.on("pageerror",e=>errors.push(e.message));
 await p.route("**/*",async r=>{
   const u=new URL(r.request().url()),s=u.pathname,q=u.searchParams;
   const send=x=>r.fulfill(x).catch(()=>{});
   if(["/","/reader.css","/reader.js","/favicon.svg","/access.js","/access.css","/icon-180.png"].includes(s))return send({path:"news_hub/web"+(s==="/"?"/index.html":s)});
   calls.push(s);let json={};
   if(s.startsWith("/media/"))return send({path:"news_hub/web/favicon.svg"});
   if(s==="/session")json={session:"test"};
   if(s==="/api/auth")json={state:"ready",sources:0,connection:"Ready"};
   if(s==="/api/chats")json={readRevision:revision,total:0,folders:{},counts:{main:2},chats:[row(10,"forum"),row(11,"channel"),row(12,"private")]};
   if(s==="/api/unread"){await sleep(80);json={readRevision:revision,changed:read?{"11":0}:{},counts:{main:read?1:2}}}
   if(s==="/api/topics/10"){await sleep(300);json={topics:[{id:2,name:"Фотография",unread:2}]}}
   if(s==="/api/preview/11"||s==="/api/open/11"){await sleep(300);json=batch()}
   if(s==="/api/rich/11/51"){await sleep(400);complete=true;json=rich}
   if(s.startsWith("/api/history/")){
     const dir=q.get("direction"),a=Number(q.get("anchor"));times.push(dir);
     await sleep(120);json={messages:Array.from({length:12},(_,i)=>item(a+(dir==="before"?-12:1)+i))};
   }
   if(s==="/api/read-all/11"){
     assert(Number(q.get("through"))>=58);
     read=true;revision++;json={ok:true,boundary:q.get("through")};
   }
   if(s==="/api/read-all/10"||s==="/api/read-all/12"){
     assert.equal(q.get("scope"),s.endsWith("/10")?"forum":"chat");
     json={ok:true,boundary:"0"};
   }
   return send({json});
 });
 await p.goto("http://127.0.0.1:18902/#ticket=test");
 const forum=p.locator('[data-cid="10"]'),channel=p.locator('[data-cid="11"]');
 await forum.hover();await sleep(620);
 const instant=async(selector,target)=>p.evaluate(([s,t])=>{document.querySelector(s).click();return !!document.querySelector(t)},[selector,target]);
 const topics=await instant('[data-cid="10"]','#threads [data-topic="2"]');
 await p.waitForSelector('#threads [data-topic="2"]');await p.locator('#threadBack').click();
 if(width<=760){
   await channel.click();
   await p.locator('[data-folder="archive"]').click();
   await sleep(280);assert(await channel.isVisible());
 }
 await channel.hover();await sleep(650);
 assert(!calls.some(s=>/^\/api\/(visible|decision|read-all|open\/11|preview\/12)/.test(s)));
 await forum.click({button:"right"});
 const action=p.getByRole("menuitem",{name:"Прочитать все темы"});
 await action.waitFor();
 if(process.env.MENU_SHOTS)await p.screenshot({path:".local/read-menu-"+width+".png"});
 assert(!calls.some(s=>s.startsWith("/api/read-all")));
 await p.keyboard.press("Escape");
 if(width<=760){
   const touch=await p.context().newCDPSession(p);
   const rect=await forum.boundingBox();
   await touch.send("Input.dispatchTouchEvent",{type:"touchStart",touchPoints:[{x:rect.x+35,y:rect.y+25}]});
   await action.waitFor();
   await touch.send("Input.dispatchTouchEvent",{type:"touchEnd",touchPoints:[]});
   await sleep(100);
   assert(await action.isVisible());
   assert(!calls.some(s=>s.startsWith("/api/read-all")));
   await p.keyboard.press("Escape");
 }
 await forum.focus();await p.keyboard.press("Shift+F10");
 await action.click();
 await p.locator('[data-cid="12"]').click({button:"right"});
 await p.getByRole("menuitem",{name:"Прочитать всё"}).click();
 await channel.click({button:"right"});
 await p.getByRole("menuitem",{name:"Прочитать всё"}).waitFor();
 await p.keyboard.press("Escape");
 assert.equal(calls.filter(s=>s==="/api/read-all/10").length,1);
 assert.equal(calls.filter(s=>s==="/api/read-all/12").length,1);
 assert(!calls.some(s=>/^\/api\/open\/(10|12)$/.test(s)));
 const posts=await instant('[data-cid="11"]','#posts [data-mid="51"]');
 await p.waitForSelector('#posts [data-mid="51"]');
 await p.waitForRequest(req=>req.url().includes("/api/rich/11/51"));
 await sleep(140);
 assert(!calls.some(s=>s.startsWith("/api/visible/")),"partial post must not be marked as read");
 const post=p.locator('#posts [data-mid="51"]');
 await post.locator(".richButton").waitFor();
 const links=await post.locator("a[href]").count();
 if(width>760)await channel.dblclick();
 else{
   await p.locator("#back").click();
   await channel.dblclick();
   await sleep(320);
   assert(await channel.isVisible());
   await channel.click();
   await p.waitForSelector('#posts [data-mid="51"]');
   await sleep(440);
 }
 await sleep(260);
 console.log({width,topics,posts,links,opens:calls.filter(x=>x==="/api/open/11").length,read});
 assert(topics&&posts);assert.equal(links,2);
 assert.equal(await post.locator('a[href^="javascript:"]').count(),0);
 assert.equal(calls.filter(x=>x==="/api/open/11").length,width>760?1:2);
 assert.equal(calls.filter(x=>x==="/api/read-all/11").length,1);await p.waitForSelector('[data-cid="11"] em',{state:"detached"});
 const doc=post.locator(".richPost");
 assert.equal(await doc.locator("h2").innerText(),"Призы");
 assert.equal(await doc.locator("ul li b").innerText(),"Проверка");
 assert(await doc.locator("blockquote").evaluate(el=>el.clientHeight>parseFloat(getComputedStyle(el).lineHeight)*3));
 assert(await doc.locator(".richTable").evaluate(el=>el.scrollWidth>el.clientWidth));
 assert(await doc.locator("caption").evaluate(el=>el.clientWidth<=el.closest(".richTable").clientWidth));
 assert(await doc.evaluate(el=>el.scrollWidth===el.clientWidth));
 const first=doc.locator("img").first();
 await first.scrollIntoViewIfNeeded();
 assert.equal(await doc.locator("details img").getAttribute("src"),null);
 assert(await first.evaluate(el=>Math.abs(el.clientHeight/el.clientWidth-1080/1280)<0.01));
 await first.press("Enter");
 assert.match(await p.locator("#mediaMeta").innerText(),/1 из 2/);
 assert.equal(await p.locator("#caption").innerText(),"Рисунок 1");
 await p.keyboard.press("ArrowRight");
 assert.match(await p.locator("#canvas img").getAttribute("src"),/block=16&/);
 assert.equal(await p.locator("#caption").innerText(),"");
 assert(await p.locator("#nextMedia").isDisabled());
 await p.keyboard.press("ArrowLeft");
 assert.match(await p.locator("#canvas img").getAttribute("src"),/block=4&/);
 await p.keyboard.press("Escape");
 await doc.locator("summary").click();
 await doc.locator("details[open] img[src]").waitFor();
 await sleep(260);
 for(const dir of ["after","before"]){
   times.length=0;
   await p.evaluate(async d=>{
     const sc=document.getElementById("scroll");
     for(let i=0;i<7;i++){
       sc.scrollTop=d==="after"?sc.scrollHeight-sc.clientHeight-600+i*8:600-i*8;
       await new Promise(r=>setTimeout(r,20));
     }
   },dir);
   assert(times.includes(dir),dir+" must start before scrolling stops");
   await sleep(300);
 }
 assert.deepEqual(errors,[]);
 await p.close();
}
(async()=>{const browser=await chromium.launch({channel:"chrome"});try{for(const width of [1280,375])await test(browser,width)}finally{await browser.close()}})().catch(e=>{console.error(e);process.exitCode=1});
