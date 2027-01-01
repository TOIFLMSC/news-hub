// Run with Playwright and Chrome from the repository root. All assets and APIs are local.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");

const post=(mid,source="11")=>({
  source,mid:String(mid),name:"Канал "+source,kind:"messageText",body:"Пост "+source+"/"+mid,
  published:1700000000+mid,revision:1,score:.8,category:"tech",picked:true,
  proof:"proof-"+source+"/"+mid,menuStamp:"stamp-"+source+"/"+mid
});
const quote=(mid,source="11")=>({mid:String(mid),source,author:"Канал "+source,text:"Цитата "+mid,pending:false});
const media={mime:"image/jpeg",width:500,height:360};
const photo=mid=>({...post(mid),kind:"messagePhoto",media,saveable:true});
const older={...post(2),published:1699913600,body:"Начало ".repeat(1200),
  forwarded:{name:"Первоисточник",chat:"42",mid:"70"},replyTo:quote(99,"42")};
const album={...post(4),manualTopic:"ai",album:"80",parts:[photo(3),photo(4)],replyTo:quote(2),interactive:true};
const later={...post(6),replyTo:quote(5),body:"Продолжение ".repeat(1200)};
const anchor={...post(5),replyTo:quote(3),replySeries:[older,album,later,post(7,"99")]};
const promoted={...post(6),replyTo:quote(5),replySeries:[older,album,post(5),{...post(7),replyTo:quote(6)}]};
const other={...post(5,"22"),published:1700000008,replyTo:quote(101,"22")};
const event={...post(10),replyTo:quote(9),story:"event",replySeries:[{...post(9),blocks:[{kind:"paragraph",body:"Полный текст"}]}]};
const pair={...post(10,"22"),story:"event"};
const first=[anchor,other,event,pair];
const second=[promoted,anchor,{...post(11),replySeries:[post(9),post(10)]}];

async function test(browser,width,deferred=false){
  const page=await browser.newPage({viewport:{width,height:820},hasTouch:width<940,isMobile:width<940});
  page.setDefaultTimeout(4500);
  const errors=[],calls=[],votes=[],topics=[],requests=[];
  const pending=new Map();
  const release=(ref,replySeries=[])=>pending.get(ref)?.({replySeries});
  const refs=["first +/1","second","missing","last","distant"];
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname;
    if(url.origin!=="http://127.0.0.1:18902")return route.abort();
    const send=options=>route.fulfill(options).catch(()=>{});
    if(["/","/reader.js","/reader.css","/favicon.svg","/access.js","/access.css","/icon-180.png"].includes(path))
      return send({path:"news_hub/web"+(path==="/"?"/index.html":path)});
    calls.push(path);
    if(path.startsWith("/media/"))return send({path:"news_hub/web/favicon.svg"});
    if(path==="/api/decision"&&req.postDataJSON().label!=="exposed")votes.push(req.postDataJSON());
    if(path==="/api/pilot/topic")topics.push(req.postDataJSON().items);
    let json={sources:2};
    if(path==="/session")json={session:"mock"};
    if(path==="/api/auth")json={state:"ready",connection:"Ready",sources:2};
    if(path==="/api/chats")json={folders:{},counts:{},total:2,chats:["11","22"].map(id=>({id,name:"Канал "+id,channel:true,active:true}))};
    if(path==="/api/open/11")json={messages:[older,anchor],boundary:"0"};
    if(path.startsWith("/api/history/"))json={messages:[]};
    if(path==="/api/original/42/99"||path==="/api/original/22/101")json={url:"about:blank"};
    if(path==="/api/timeline"){
      const next=url.searchParams.get("cursor");
      const mode=url.searchParams.get("mode");
      if(deferred==="rewind"){
        const early={...post(1),feedKey:"a".repeat(16)};
        const middle={...post(2),replyTo:quote(1),category:"science",feedKey:"b".repeat(16),replySeries:[early]};
        const parent={...post(3),replyTo:quote(2)};
        const lead={...post(4),replyTo:quote(3),feedKey:"c".repeat(16),replySeries:[early,middle,parent]};
        const branch={...post(5),replyTo:quote(2),feedKey:"d".repeat(16),replySeries:[early,middle]};
        if(url.searchParams.has("omit")){
          requests.push(url.searchParams.get("omit"));
          return send({json:{items:[{...parent,category:"politics",manualTopic:"politics"}],threshold:.5,queued:0}});
        }
        return send({json:{items:[lead,branch,middle],next:"old",threshold:.5,queued:0,topicCounts:{tech:1,science:1}}});
      }
      if(deferred){
        const ref=url.searchParams.get("series");
        if(ref){
          requests.push(ref);
          const result=await new Promise(resolve=>pending.set(ref,resolve));
          pending.delete(ref);
          if(ref==="missing")return send({status:404,json:{}});
          return send({json:result});
        }
        const items=refs.map((replyRef,i)=>({...post(10+i*10),replyRef,replyTo:quote(9+i*10),
          body:i===3?"Длинная публикация ".repeat(900):"Пост "+i}));
        return send({json:{items,threshold:.5,sources:2,queued:0,topicCounts:{tech:5}}});
      }
      if(url.searchParams.get("category")==="tech")return send({json:{
        items:[anchor],threshold:.5,sources:2,queued:0,topicCounts:{tech:1}
      }});
      json={items:next?second:first,threshold:.5,sources:2,queued:0,topicCounts:{tech:6},
        next:!next&&mode==="all"?"second":null};
    }
    return send({json});
  });
  await page.addInitScript(()=>{
    window.open=()=>({location:{replace(){}},close(){}});
  });
  const card=(mid,source=11)=>page.locator(`#posts article[data-source="${source}"][data-mid="${mid}"]`);
  const click=selector=>page.locator(selector).first().click();
  const action=async (item,name)=>{
    await item.locator(".more").click();
    await page.locator(".feedPanel").getByRole("button",{name}).click();
  };
  const order=()=>page.locator("#posts article").evaluateAll(nodes=>nodes.map(n=>n.dataset.source+"/"+n.dataset.mid));
  const scroll=async(mid,block)=>card(mid).evaluate((el,block)=>el.scrollIntoView({block,behavior:"instant"}),block);
  await page.goto("http://127.0.0.1:18902/#ticket=test");
  await click("#news");
  if(deferred==="rewind"){
    await card(4).locator(".more").waitFor();
    assert.equal(await card(5).evaluate(el=>el.classList.contains("replyNext")),false);
    assert.equal(await card(4).evaluate(el=>el.classList.contains("replyContinues")),false);
    assert.equal(await card(1).evaluate(el=>el.closest(".topicSection").dataset.section),"science");
    await action(card(4),/Изменить тему/);
    await click(".topicChooser [data-section=politics]");
    await card(3).locator(".savePost").waitFor();
    assert.deepEqual(requests,["c".repeat(16)+"d".repeat(16)+"b".repeat(16)]);
    assert.deepEqual(topics[0].map(m=>m.mid),["3","4"]);
    assert.equal(await card(3).count(),1);
    assert.equal(await card(1).evaluate(el=>el.closest(".topicSection").dataset.section),"science");
    assert.deepEqual(errors,[]);
    await page.close();
    console.log("Series cursor OK");
    return;
  }
  if(deferred){
    await card(10).locator(".feedActions").waitFor();
    const until=async fn=>{
      for(let i=0;i<100&&!fn();i++)await page.waitForTimeout(20);
      assert.ok(fn());
    };
    await until(()=>requests.length===2);
    assert.deepEqual(requests,refs.slice(0,2));
    assert.equal(await page.locator(".replyContext").count(),0);
    await page.evaluate(()=>{
      Object.defineProperty(document,"hidden",{value:true,configurable:true});
      document.dispatchEvent(new Event("visibilitychange"));
    });
    release(refs[0],[post(9)]);
    await page.waitForTimeout(160);
    assert.equal(await card(9).count(),0);
    assert.equal(requests.length,2);
    await page.evaluate(()=>{
      delete document.hidden;
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await card(9).waitFor();
    assert.equal(await page.locator("#scroll").evaluate(el=>el.scrollTop),0);
    await until(()=>requests.length===3);
    release(refs[2]);
    await until(()=>requests.length===4);
    await scroll(20,"start");
    const top=await card(20).evaluate(el=>el.getBoundingClientRect().top);
    release(refs[1],[{...post(19),body:"Начало ".repeat(500)}]);
    await card(19).waitFor();
    assert.ok(Math.abs(await card(20).evaluate(el=>el.getBoundingClientRect().top)-top)<2);
    assert.deepEqual(requests,refs.slice(0,4));
    await click('#modes [data-mode="missed"]');
    await card(10).locator(".feedMark").waitFor();
    release(refs[3],[post(39)]);
    await page.waitForTimeout(200);
    assert.equal(await page.locator(".replyContext").count(),0);
    assert.deepEqual(requests,refs.slice(0,4));
    assert.deepEqual(errors,[]);
    await page.close();
    console.log("Deferred series OK");
    return;
  }
  await card(2).waitFor();
  assert.deepEqual(await order(),["11/2","11/4","11/5","11/6","22/5","11/9","11/10","22/10"]);
  assert.equal(await page.locator("#posts .contextLabel").count(),4);
  assert.match(await card(2).locator(".origin").innerText(),/Переслано из\s+Первоисточник/);
  assert.match(await card(2).locator(".quote").innerText(),/Цитата 99/);
  assert.equal(await card(9).locator(".richPost").innerText(),"Полный текст");
  assert.equal(await card(4).locator("footer,.rankNote,.savePost,.messageMenu,.interactions").count(),0);
  assert.equal(await card(5).locator(".savePost,.feedActions,.more,.why").count(),4);
  assert.equal(await card(4).locator(".by time").count(),1);
  assert.equal(await card(4).locator(".by .contextLabel").innerText(),"Контекст");
  assert.equal(await card(4).evaluate(el=>el.classList.contains("replyDay")),true);
  assert.equal(await page.locator("#posts").evaluate(el=>el.scrollWidth<=el.clientWidth),true);
  await page.waitForTimeout(1650);
  assert.deepEqual(votes,[]);
  const original=page.waitForResponse(/\/api\/original\/42\/99$/);
  await card(2).locator(".quote").click();
  await original;
  assert.ok(calls.includes("/api/original/42/99"));
  await card(5).locator(".quote").click();
  await card(4).and(page.locator(".highlight")).waitFor();
  await card(4).locator(".album img").first().click();
  await page.locator("#viewer[open]").waitFor();
  assert.equal(await page.locator("#shareMedia").isVisible(),false);
  assert.match(await page.locator("#caption").innerText(),/Пост 11\/3/);
  await click("#nextMedia");
  assert.match(await page.locator("#caption").innerText(),/Пост 11\/4/);
  assert.equal(await page.locator("#nextMedia").isDisabled(),true);
  await click("#exitMedia");
  await scroll(6,"center");
  await page.waitForTimeout(1650);
  assert.deepEqual(votes,[]);
  await action(card(5),/Переслать/);
  await click("#picker .pickMore");
  assert.equal(await page.locator("#picker .pickRow").count(),2);
  await page.keyboard.press("Escape");
  await click("#moreFeed");
  await card(6).locator(".savePost").waitFor();
  assert.deepEqual(await order(),["11/2","11/4","11/5","11/6","11/7","22/5","11/9","11/10","22/10","11/11"]);
  assert.equal(await card(6).locator(".contextLabel").count(),0);
  assert.equal(await card(5,22).locator(".savePost").count(),1);
  assert.equal(await page.locator("#posts .contextLabel").count(),4);
  await action(card(5),/Изменить тему/);
  assert.match(await page.locator("#dialogTitle").innerText(),/Тема серии.*5/);
  await click(".topicChooser [data-section=science]");
  await page.locator(".topicSection[data-section=science] article[data-mid='6']").waitFor();
  assert.deepEqual(topics[0].map(m=>m.source+"/"+m.mid),["11/2","11/4","11/5","11/6","11/7"]);
  assert.deepEqual(topics[0].map(m=>m.expected),[null,"ai",null,null,null]);
  assert.ok(topics[0].every(m=>m.category==="science"));
  assert.equal(await page.locator(".topicSection[data-section=science] article").count(),5);
  assert.equal(await card(5,22).evaluate(el=>el.message.category),"tech");
  await click("#toast button");
  await page.locator(".topicSection[data-section=science]").waitFor({state:"detached"});
  assert.deepEqual(topics[1].map(m=>m.category),[null,"ai",null,null,null]);
  assert.ok(topics[1].every(m=>m.expected==="science"));
  await card(4).locator(".editTopic").click();
  assert.match(await page.locator("#dialogTitle").innerText(),/Тема серии.*5/);
  await page.keyboard.press("Escape");
  await click(".story .storyActions button");
  assert.equal(await page.locator("#picker .pickRow").count(),2);
  await page.keyboard.press("Escape");
  await action(card(10),/Изменить тему/);
  await click(".topicChooser [data-section=economy]");
  await page.locator(".topicSection[data-section=economy] .story").waitFor();
  assert.deepEqual(topics.at(-1).map(m=>m.source+"/"+m.mid),["11/9","11/10"]);
  assert.equal(await card(10,22).evaluate(el=>el.message.manualTopic),undefined);
  await click("#toast button");
  await page.locator(".topicSection[data-section=tech] .story").waitFor();
  await action(card(10,22),/Изменить тему/);
  await click(".topicChooser [data-section=science]");
  await page.locator(".topicSection[data-section=science] .story").waitFor();
  assert.deepEqual(topics.at(-1).map(m=>m.source+"/"+m.mid),["11/10","22/10"]);
  await click(".story .storyHeading button");
  await page.locator(".story").waitFor({state:"detached"});
  assert.equal(await card(9).count(),1);
  assert.equal(await card(9).locator(".contextLabel").count(),1);
  await click('#modes [data-mode="selected"]');
  await card(5).locator(".feedMark").waitFor();
  assert.equal(await page.locator("#posts .contextLabel").count(),4);
  if(width===1280){
    await click('#priorityList [data-section=tech] .topicJump');
    await card(10).waitFor({state:"detached"});
    await action(card(5),/Изменить тему/);
    await click(".topicChooser [data-section=games]");
    await page.locator(".topicSection[hidden]").waitFor({state:"attached"});
    await click("#toast button");
    await card(4).locator(".editTopic").waitFor();
    assert.equal(await page.locator(".replyContext").count(),3);
    await click('#priorityList [data-section=all] .topicJump');
    await card(10).waitFor();
  }
  await click('#modes [data-mode="missed"]');
  await card(5).locator(".feedMark").waitFor();
  assert.equal(await page.locator("#posts .contextLabel").count(),0);
  await click("#tg");
  await click('#chats [data-cid="11"]');
  await card(5).waitFor();
  assert.equal(await page.locator("#posts .contextLabel").count(),0);
  assert.equal(await card(5).locator(".votes").count(),1);
  assert.equal(await page.locator("#posts article").count(),2);
  assert.ok(!votes.some(v=>v.source==="11"&&["2","4","7","9"].includes(v.mid)));
  assert.ok(!calls.some(path=>path.startsWith("/api/gallery/")||path.startsWith("/api/reply/")));
  assert.deepEqual(errors,[]);
  await page.close();
  console.log(width,"OK");
}
(async()=>{
  const browser=await chromium.launch({channel:"chrome"});
  try{
    for(const width of [390,768,1280])await test(browser,width);
    await test(browser,768,true);
    await test(browser,768,"rewind");
  }
  finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
