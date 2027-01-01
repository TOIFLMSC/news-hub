const {chromium}=require("playwright");
const {strict:assert}=require("node:assert"),path=require("node:path");
const web=path.join(__dirname,"../news_hub/web");
const wait=ms=>new Promise(r=>setTimeout(r,ms));
async function fixture(browser,width,task="",mixed=false){
  const page=await browser.newPage({viewport:{width,height:850},hasTouch:true,serviceWorkers:"block"});
  page.setDefaultTimeout(3500);
  const decisions=[],requests=[],errors=[],answers=[],times=[],controls=[];
  const read=new Set(),votes=new Map(),failures=[],timeFailures=[];
  const rows=["Измерения","Проверка","Новости"].map((name,i)=>({
    name,source:String(i+10),mid:"22",body:"Синтетический оригинал "+i,published:1798110000+i,
    revision:3,menuStamp:"stamp"+i,category:"tech",score:i===2?.3:.8,story:"event"+i,
    feedKey:"key"+i,proof:"proof"+i,picked:i!==2,reasons:["Похожая тема"],copies:i===0?1:0,
    earlier:i===1?1:0,exportable:i!==1,kind:"messageText",rateable:true
  }));
  if(mixed){
    const first=rows[0];
    rows.splice(0,rows.length,...[1,2,3,4,5,6].map(mid=>({
      ...first,mid:String(mid),body:"Публикация "+mid,story:"event"+mid,feedKey:"key"+mid,
      picked:mid!==1,earlier:mid===6?1:0
    })));
  }
  let confirmed=false,skipped=false;
  const report={lines:["Проверено 2 из 8"],variant:"B",trial:null,applicable:[],canStart:true,
    sections:[{title:"Полные окна",lines:["Разобрано 2 события"]}]};
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*",async route=>{
    const r=route.request(),url=new URL(r.url()),q=url.pathname,p=url.searchParams;
    if(url.origin!=="http://127.0.0.1:18902")return route.abort();
    if(q==="/reader.css")return route.fulfill({contentType:"text/css",body:
      require("node:fs").readFileSync(path.join(web,"reader.css"),"utf8")+"\nhtml.largeTest #posts .feedActions button{font-size:28px}"});
    if(["/","/reader.js","/access.js"].includes(q))return route.fulfill({
      path:path.join(web,q==="/"?"index.html":q.slice(1)),headers:{"Content-Security-Policy":"default-src 'self'; img-src 'self' blob:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"}
    });
    const body=r.postDataJSON(),mode=p.get("mode");
    requests.push({q,body,mode,params:p});
    let json={};
    if(q==="/session")json={session:"mock"};
    if(q==="/api/auth")json={state:"ready",connection:"Ready",sources:3};
    if(q==="/api/chats")json={chats:[],folders:{},order:["main"],counts:{},total:3};
    if(q==="/api/open/10")json={messages:[rows[0]],boundary:"0"};
    if(q==="/api/feed/report")json=report;
    if(q==="/api/feed/control"){
      controls.push(body);
      if(body.action==="incomplete"&&report.failNotice)return route.fulfill({status:500,json:{}});
      if(body.action==="skip_window"){
        if(report.rejectConfirmation)return route.fulfill({status:409,json:{}});
        skipped=true;
      }
      if(body.action==="confirm"){
        if(report.rejectConfirmation)return route.fulfill({status:409,json:{}});
        confirmed=true;
      }
      if(body.action==="start"){
        read.clear();
        report.trial={id:"trial1",status:"reading",mode:"selected"};
      }
      if(body.action==="finish")report.trial.status="pending";
      if(body.action==="followup")report.trial=null;
      if(body.action==="apply")report.applicable=[];
      if(body.action==="rollback"){report.variant="A";report.paused=true}
      if(body.action==="resume")report.paused=false;
      json=report;
    }
    if(q==="/api/feed/anchor")report.anchor=body;
    if(q==="/api/timeline"){
      const items=rows.map(m=>({...m,selectedRead:read.has(m.source),label:votes.get(m.source)||null}))
        .filter(m=>mode==="selected"?m.picked&&(!m.selectedRead||p.has("include_read")):mode==="missed"?!m.picked:mode==="saved"?m.savedPost:true);
      json={items,threshold:.5,next:null,sources:3,queued:0};
      if(mode==="review"){
        const task=p.get("task"),done=answers.filter(a=>a.question.startsWith(task)).length;
        const full=task==="full"&&!report.plainFull,total=full?2:1;
        const summary=answers.filter(a=>a.question.startsWith(task)).map((a,i)=>({
          title:"Публикация №"+(i+1),role:a.role,answer:a.answer,parentTitle:a.parent?"Публикация №1":null
        }));
        json={items:done===total?[]:[{...rows[done],question:task+(done+1)}],
          progress:{day:"2027-01-01",done,total,window:full,blind:!done,
            prior:done?[{question:task+"1",title:"Публикация №1"}]:[],
            summary,needsConfirmation:full&&done===total&&!confirmed},next:null};
        if(task==="check"&&report.window){
          const summary=[
            {question:"q1",title:"Публикация №1",answer:"no",role:"new",parent:null,original:rows[0]},
            {question:"q2",title:"Публикация №2",answer:"yes",role:"copy",parent:"q1",original:null},
            {question:"q3",title:"Публикация №3",answer:"skip",role:null,parent:null,original:rows[2]},
            {question:"q4",title:"Публикация №4",answer:"yes",role:"update",parent:"q1",original:rows[1]},
            {question:"q5",title:"Публикация №5",answer:"no",role:"new",parent:null,original:{...rows[0],mid:"33"}}
          ];
          const progress={day:"2027-01-02",done:5,total:5,window:true,needsConfirmation:!confirmed&&!skipped};
          if(progress.needsConfirmation)progress.summary=summary;
          else if(skipped)progress.skipped=true;
          else if(report.legacySummary)progress.summary=summary.map(item=>({...item,original:null}));
          json={items:[],next:null,progress};
        }
      }
    }
    if(q==="/api/decision"){
      decisions.push(body);
      if(failures.length&&failures[0].label===body.label){
        const failure=failures.shift();
        if(failure.wait)await failure.wait;
        return route.fulfill({status:failure.status,json:{}});
      }
      if(body.mode==="selected"&&!["unread","remove","exposed"].includes(body.label))read.add(body.source);
      if(body.label==="unread")read.delete(body.source);
      if(!["seen","exposed","unread"].includes(body.label))votes.set(body.source,body.label==="remove"?null:body.label);
      json={sources:3,proof:"renewed"+body.source,selectedRead:read.has(body.source),label:votes.get(body.source)||null};
    }
    if(q==="/api/feed/answer"){answers.push(body);json={ok:true}}
    if(q==="/api/pilot/time"){
      times.push(body);
      const failure=timeFailures.shift();
      if(failure?.wait)await failure.wait;
      if(failure?.abort)return route.abort();
      if(failure?.status)return route.fulfill({status:failure.status,json:{}});
    }
    if(q==="/api/pilot/bookmark"){
      json={saved:p.get("save")==="true"};
      rows.find(m=>m.source===p.get("source")).savedPost=json.saved;
    }
    return route.fulfill({json});
  });
  await page.goto("http://127.0.0.1:18902/#ticket=mock"+(task?"&task="+task:""));
  const click=selector=>page.locator(selector).first().click();
  if(!task)await click("#news");
  await page.waitForSelector("#posts article");
  return {page,click,decisions,requests,errors,answers,times,report,read,votes,controls,failures,timeFailures};
}
async function test(browser,width){
  const {page,click,decisions,errors,answers,times,report,requests,controls,read,votes}=await fixture(browser,width);
  const named=(text,scope="body")=>page.locator(scope).getByRole("button",{name:text,exact:true}).first().click();
  const mode=async key=>{
    await click('[data-mode="'+key+'"]');
    await page.waitForSelector(key==="review"?".reviewNav":"#posts article");
  };
  const seen=()=>decisions.filter(d=>d.label==="seen");
  const checkNavigation=async()=>{
    for(const publicMode of [true,false]){
      const result=await page.evaluate(hidden=>{
        document.getElementById("pilotReport").hidden=hidden;
        const modes=document.getElementById("modes");
        const bar=document.querySelector(".feedTop");
        const items=[...bar.querySelectorAll("button")].filter(b=>!b.hidden&&b.offsetWidth);
        return {tabs:modes.children.length,visible:items.length,
          clipped:items.filter(b=>b.getBoundingClientRect().right>bar.getBoundingClientRect().right+.5||
            b.getBoundingClientRect().left<bar.getBoundingClientRect().left||b.scrollWidth>b.clientWidth).map(b=>b.textContent),
          overflow:modes.scrollWidth-modes.clientWidth};
      },publicMode);
      assert.deepEqual(result,{tabs:4,visible:(publicMode?7:8)-(width>940?1:0),clipped:[],overflow:0},JSON.stringify({width,publicMode,result}));
    }
  };
  const checkRows=async()=>{
    const result=await page.locator(".feedActions").evaluateAll(rows=>rows.map(row=>{
      const buttons=[...row.querySelectorAll("button")].filter(b=>b.offsetWidth).map(b=>b.getBoundingClientRect());
      return buttons.length===5&&buttons.every((b,i)=>b.width>=44&&b.height>=44&&b.y===buttons[0].y&&
        (!i||buttons[i-1].right<=b.left)&&b.right<=row.getBoundingClientRect().right+.5);
    }));
    assert(result.length&&result.every(Boolean),width+" "+result);
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  };
  try{
    await wait(520);
    assert.deepEqual(seen(),[]);
    assert(decisions.some(d=>d.label==="exposed"&&d.hint));
    await checkNavigation();
    await checkRows();
    await click(".why");
    await page.waitForSelector(".feedPanel");
    assert((await page.innerText(".feedPanel")).includes("Похожая тема"));
    await page.keyboard.press("Escape");
    await page.waitForSelector("#picker",{state:"hidden"});
    assert(await page.evaluate(()=>document.activeElement.classList.contains("why")));
    await click(".chooseReason");
    await click("#close");
    assert(!decisions.some(d=>d.label==="dislike"));
    await click(".chooseReason");
    await named("Уже видел",".feedPanel");
    await page.waitForSelector(".down.chosen");
    assert.equal(votes.get("10"),"repeat");
    assert.equal(decisions.at(-1).proof,"renewed10");
    await click(".down.chosen");
    await page.waitForSelector(".down.chosen",{state:"hidden"});
    assert.equal(votes.get("10"),null);
    await click('article[data-source="11"] .more');
    assert(!(await page.innerText(".feedPanel")).includes("Переслать"));
    await click("#close");
    await checkRows();
    await page.evaluate(()=>document.documentElement.classList.add("largeTest"));
    await wait(80);
    await checkRows();
    await page.evaluate(()=>document.documentElement.classList.remove("largeTest"));
    await mode("selected");
    await wait(530);
    assert(seen().length&&seen().every(d=>d.mode==="selected"));
    assert(seen().every(d=>d.proof&&d.stamp&&d.actionId));
    assert.equal(read.size,2);
    assert(requests.some(r=>r.q==="/api/feed/anchor"));
    await click(".up");
    await page.waitForSelector(".up.chosen");
    await click(".more");
    await named("Отметить непрочитанным в подборке",".feedPanel");
    await page.waitForFunction(()=>!document.querySelector("article .feedStatus").textContent.includes("Читали"));
    assert.equal(votes.get("10"),"like");
    await click("#reloadFeed");
    await page.waitForSelector(".up.chosen");
    await named("Прочитанные","#feedNotice");
    await page.waitForFunction(()=>document.querySelectorAll("#posts article").length===2);
    assert(requests.some(r=>r.params.has("include_read")));
    await named("Копии · 1");
    await page.waitForSelector("#feedNotice button");
    assert(requests.some(r=>r.params.get("copies_of")==="key0"));
    await named("К подборке","#feedNotice");
    await named("Продолжить","#feedNotice");
    await page.waitForSelector("#feedNotice button");
    assert(requests.some(r=>r.params.get("resume")==="true"));
    await named("К подборке","#feedNotice");
    await named("Прочитанные","#feedNotice");
    await page.waitForSelector(".savePost");
    await click(".savePost");
    await page.waitForSelector('.savePost[aria-pressed="true"]');
    await click("#savedPosts");
    await page.waitForSelector("#posts article");
    await wait(370);
    assert(seen().every(d=>d.mode==="selected"));
    await mode("missed");
    await click(".up");
    await page.waitForSelector(".up.chosen");
    assert(decisions.some(d=>d.mode==="missed"&&d.label==="like"));
    await mode("review");
    const start=decisions.length;
    await wait(400);
    assert.equal(decisions.length,start);
    assert.equal(await page.locator(".feedActions,.feedStatus,.savePost,.originalLink,.interactions").count(),0);
    await named("Да",".reviewAnswers");
    await page.locator(".reviewDetails input").check();
    await named("Сохранить ответ");
    await page.waitForSelector(".reviewNext");
    assert.equal(answers[0].important,true);
    assert.equal(answers[0].stamp,"stamp0");
    await named("Помочь подборке",".reviewNav");
    await page.waitForSelector(".reviewAnswers");
    await named("Нет",".reviewAnswers");
    await page.selectOption(".reviewDetails select","topic");
    await named("Сохранить ответ");
    await page.waitForSelector(".reviewNext");
    assert.equal(answers[1].reason,"topic");
    assert.equal(decisions.length,start);
    await named("Читать всё");
    await page.waitForSelector("#feedNotice .primary");
    await wait(540);
    assert(!seen().some(d=>d.mode==="all"));
    await click("#feedNotice .primary");
    await wait(180);
    assert(!seen().some(d=>d.mode==="all"));
    await wait(230);
    assert(seen().some(d=>d.mode==="all"));
    if(width===375){
      await mode("review");
      await named("Полная сверка");
      await page.waitForSelector(".reviewAnswers");
      await named("Нет",".reviewAnswers");
      await named("Сохранить ответ");
      await page.waitForSelector('article[data-source="11"]');
      assert.equal(answers.at(-1).role,"new");
      assert.equal(answers.at(-1).parent,undefined);
      await named("Да",".reviewAnswers");
      await page.selectOption(".reviewDetails select:first-of-type","update");
      await named("Сохранить ответ");
      await page.waitForSelector(".reviewNext");
      assert.equal(answers.at(-1).parent,"full1");
      assert.equal(answers.at(-1).role,"update");
      assert.match(await page.locator(".feedEmpty").innerText(),/Существенное продолжение · Публикация №1/);
      await named("Подтвердить разбор");
      await page.getByRole("button",{name:"Подтвердить разбор"}).waitFor({state:"detached"});
      await page.waitForSelector(".reviewNext");
      assert.equal(controls.at(-1).action,"confirm");
      assert.equal(controls.at(-1).day,"2027-01-01");
      assert.equal(await page.getByRole("button",{name:"Подтвердить разбор"}).count(),0);
      await named("Отчёт");
      await named("Начать измерение");
      await page.waitForSelector('#modes [data-mode="selected"][aria-pressed="true"]');
      assert(requests.some(r=>r.params.get("trial")==="trial1"));
      await click(".up");
      await page.waitForFunction(()=>activeSeconds>0);
      await page.evaluate(()=>{
        const first=posts.querySelector("article");
        first.querySelector("p").textContent="Длинная публикация ".repeat(420);
        sc.scrollTop=0;
        schedule();
      });
      await page.waitForFunction(()=>activeReferences.length===1&&activeReferences[0].source==="10");
      await page.waitForFunction(()=>activeSeconds>0);
      await page.evaluate(()=>{sc.scrollTop=sc.scrollHeight});
      await page.waitForFunction(()=>activeReferences.some(m=>m.source==="11"));
      await page.waitForFunction(()=>activeSeconds>0);
      await named("Завершить порцию");
      await page.waitForFunction(()=>!document.getElementById("feedNotice").textContent.includes("Завершить"));
      const intervals=times.filter(t=>t.trial==="trial1"&&t.mode==="selected");
      assert.deepEqual(intervals[0].references,[{source:"10",mid:"22",revision:3},{source:"11",mid:"22",revision:3}]);
      assert.deepEqual(intervals[1].references,[{source:"10",mid:"22",revision:3}]);
      assert(intervals.at(-1).references.some(m=>m.source==="11"));
      assert(intervals.every(t=>t.seconds>=1&&t.seconds<=15));
      await mode("review");
      await named("Полная сверка");
      await page.waitForSelector(".reviewNext");
      report.trial.status="due";
      await mode("review");
      await named("Отчёт");
      await named("Не знаю");
      assert.equal(controls.at(-1).minutes,null);
      await named("Остановить сравнение и вернуть A");
      await named("Отмена",".feedPanel");
      assert.equal(controls.at(-1).action,"followup");
      await named("Остановить сравнение и вернуть A");
      await named("Подтвердить остановку");
      await named("Возобновить сравнение");
      assert.equal(controls.at(-1).action,"rollback");
      await named("Подтвердить возобновление");
      await page.waitForFunction(()=>document.querySelector(".feedPanel").textContent.includes("Остановить сравнение"));
      assert.equal(controls.at(-1).action,"resume");
    }
    assert.deepEqual(errors,[]);
    console.log("Passed",width);
  }finally{await page.close()}
}
async function failures(browser){
  const {page,click,failures,decisions,errors}=await fixture(browser,375);
  try{
    await page.waitForSelector(".up");
    await wait(600);
    failures.push({label:"dislike",status:503});
    await click(".down");
    await page.waitForSelector("#toast button");
    assert.equal(await page.locator(".down.chosen").count(),0);
    await click("#toast button");
    await page.waitForSelector(".down.chosen");
    const retry=decisions.filter(d=>d.label==="dislike");
    assert.equal(retry.length,2);
    assert.deepEqual(retry[0],retry[1]);
    failures.push({label:"like",status:409});
    await click(".up");
    await page.waitForSelector("#toast");
    assert.equal(await page.locator(".up.chosen").count(),0);
    await click("#reloadFeed");
    await page.waitForSelector(".up");
    await click(".chooseReason");
    await page.getByRole("button",{name:"Реклама",exact:true}).click();
    await page.waitForSelector("#toast button");
    assert.equal(await page.locator("#posts article").count(),2);
    await click("#toast button");
    await page.waitForFunction(()=>document.querySelectorAll("#posts article").length===3);
    assert.equal(await page.locator(".down.chosen").count(),1);
    await click("#appearance");
    await page.getByRole("button",{name:"Скрыть отметки подборки"}).click();
    await page.waitForSelector(".up");
    assert.equal(await page.locator(".feedMark").count(),0);
    assert.equal(await page.locator(".why").first().getAttribute("aria-label"),"О подборке");
    assert(!decisions.some(d=>d.label==="seen"));
    await page.locator("#scroll").hover();
    await page.mouse.wheel(0,150);
    await wait(430);
    assert(decisions.some(d=>d.label==="seen"&&d.mode==="all"));
    assert.deepEqual(errors,[]);
    console.log("Retries, stale vote, ad undo, hide hints, wheel");
  }finally{await page.close()}
}
async function lateReadConflict(browser,label){
  const {page,click,decisions,votes,failures,errors}=await fixture(browser,375);
  let release;
  const waitForVote=new Promise(resolve=>{release=resolve});
  try{
    const first=page.locator('article[data-source="10"]');
    await page.waitForFunction(()=>!pendingWrites.size);
    failures.push({label,status:409,wait:waitForVote});
    const pending=page.waitForRequest(r=>r.url().endsWith("/api/decision")&&r.postDataJSON().label===label);
    if(label==="exposed")await click("#reloadFeed");
    else await click("#feedNotice .primary");
    assert.equal((await pending).postDataJSON().source,"10");
    await first.locator(".up").click();
    await first.locator(".up.chosen").waitFor();
    const proof=await first.evaluate(card=>card.message.proof);
    release();
    await page.waitForFunction(()=>!pendingWrites.size);
    assert.equal(await first.evaluate(card=>card.message.proof),proof);
    assert.doesNotMatch(await page.locator("#toast").innerText(),/Обнови ленту/);
    await first.locator(".up").click();
    await first.locator(".up.chosen").waitFor({state:"detached"});
    assert.equal(votes.get("10"),null);
    await first.locator(".down").click();
    await first.locator(".down.chosen").waitFor();
    assert.equal(votes.get("10"),"dislike");
    assert.deepEqual(decisions.filter(d=>d.source==="10"&&["like","remove","dislike"].includes(d.label)).map(d=>d.label),
      ["like","remove","dislike"]);
    failures.push({label:"like",status:409});
    await first.locator(".up").click();
    await page.waitForFunction(()=>document.querySelector("#toast").textContent.includes("Обнови ленту"));
    const removals=()=>decisions.filter(d=>d.source==="10"&&d.label==="remove").length;
    await first.locator(".down").click();
    await wait(100);
    assert.equal(removals(),1);
    assert.equal(votes.get("10"),"dislike");
    failures.push({label:"like",status:403});
    const other=page.locator('article[data-source="11"]');
    await other.locator(".up").click();
    await other.waitFor({state:"detached"});
    assert.equal(votes.has("11"),false);
    assert.deepEqual(errors,[]);
    console.log("Late conflict",label,"and rejected votes");
  }finally{release();await page.close()}
}
async function earlierRecommendations(browser){
  const {page,click,errors}=await fixture(browser,375,"",true);
  const open=()=>click('article[data-mid="6"] .why');
  const link=page.locator(".feedPanel button").filter({hasText:"Ранее в канале"});
  try{
    await page.evaluate(()=>{
      const cards=[...posts.querySelectorAll("article")];
      for(const card of cards)card.scrollIntoView=()=>window.jumped=card.dataset.mid;
      pilotStatus.access={through:{"10":"2"}};
      marked.add("10/3");
      cards[3].hidden=true;
    });
    await open();
    await link.click();
    assert.equal(await page.evaluate(()=>window.jumped),"5");
    await open();
    await page.evaluate(()=>{pilotStatus.access.through["10"]="5";window.jumped=null});
    await link.click();
    assert.equal(await page.evaluate(()=>window.jumped),null);
    await open();
    assert.equal(await link.count(),0);
    await page.keyboard.press("Escape");
    await page.evaluate(()=>{
      pilotStatus.access.through["10"]="2";
      posts.querySelector('article[data-mid="5"]').remove();
    });
    await open();
    assert.equal(await link.count(),0);
    assert.deepEqual(errors,[]);
    console.log("Earlier recommendations: rejected, read, hidden, boundary and removed");
  }finally{await page.close()}
}
async function reviewTime(browser){
  const {page,click,report,times,errors}=await fixture(browser,375);
  try{
    report.trial={id:"trial2",mode:"selected",status:"pending"};
    report.plainFull=true;
    await click('[data-mode="review"]');
    await page.waitForSelector(".reviewAnswers");
    await click('[data-answer="yes"]');
    await page.waitForFunction(()=>activeSeconds>0);
    await page.getByRole("button",{name:"Помочь подборке",exact:true}).click();
    await page.waitForFunction(()=>reviewTimingTask==="help");
    await click('[data-answer="no"]');
    await page.waitForFunction(()=>activeSeconds>0);
    await page.getByRole("button",{name:"Полная сверка",exact:true}).click();
    await page.waitForFunction(()=>reviewTimingTask==="full");
    await click('[data-answer="no"]');
    await page.waitForFunction(()=>activeSeconds>0);
    await click('[data-mode="all"]');
    await page.waitForSelector("#feedNotice .primary");
    const intervals=times.filter(t=>t.mode==="review");
    assert.deepEqual(intervals.map(t=>t.task),["check","help","full"]);
    assert(intervals.slice(0,2).every(t=>t.trial==="trial2"&&t.references.length===0));
    assert.deepEqual(intervals.at(-1),{mode:"review",task:"full",seconds:intervals.at(-1).seconds});
    assert.deepEqual(errors,[]);
    console.log("Review timing without references");
  }finally{await page.close()}
}
async function windowSummary(browser,width){
  const {page,click,report,decisions,controls,errors,times,timeFailures}=await fixture(browser,width);
  try{
    report.window=true;
    report.legacySummary=width===375;
    report.trial={id:"window-test",mode:"selected",status:"pending"};
    await click('[data-mode="review"]');
    const summary=page.locator(".reviewSummary");
    await summary.waitFor();
    const start=decisions.length;
    assert.deepEqual(await summary.locator("article").evaluateAll(cards=>cards.map(c=>c.dataset.source+"/"+c.dataset.mid)),
      ["10/22","12/22","11/22","10/33"]);
    assert.match(await summary.innerText(),/Публикация №2 · Недоступно/);
    assert.doesNotMatch(await summary.innerText(),/Похожая тема|В подборке|Ниже порога|Балл|Порог/);
    assert.equal(await summary.locator(".savePost,.feedActions,.originalLink,.interactions,.reviewAnswers").count(),0);
    assert.equal(await summary.locator("article").nth(1).locator("select").count(),0);
    const last=summary.locator("article").last(),role=last.getByLabel("Роль публикации"),parent=last.getByLabel("Ранее отмеченная публикация");
    assert.deepEqual(await parent.locator("option").evaluateAll(options=>options.map(o=>o.value)),["q1","q4"]);
    await role.selectOption("copy");
    await parent.selectOption("q4");
    await summary.locator("article").nth(2).getByLabel("Роль публикации").selectOption("new");
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth&&posts.scrollWidth<=posts.clientWidth));
    await page.waitForFunction(()=>activeSeconds>0);
    timeFailures.push({status:500});
    if(width===375){
      report.rejectConfirmation=true;
      await click(".reviewSummary .primary");
      await page.getByRole("button",{name:"Обновить",exact:true}).waitFor();
      assert.equal(await page.locator("#posts article").count(),0);
      report.rejectConfirmation=false;
      await page.getByRole("button",{name:"Обновить",exact:true}).click();
      await summary.waitFor();
      await role.selectOption("copy");
      await parent.selectOption("q4");
      await summary.locator("article").nth(2).getByLabel("Роль публикации").selectOption("new");
    }
    await click(".reviewSummary .primary");
    await summary.waitFor({state:"detached"});
    await page.waitForSelector(".reviewNext");
    assert.deepEqual(controls.at(-1).links,[
      {question:"q1",role:"new",parent:null},
      {question:"q4",role:"new",parent:null},
      {question:"q5",role:"copy",parent:"q4"}
    ]);
    assert.equal(controls.at(-1).day,"2027-01-02");
    assert.doesNotMatch(await page.locator("#posts").innerText(),/Недоступно/);
    await click("#reloadFeed");
    await page.waitForSelector(".reviewNext");
    assert.doesNotMatch(await page.locator("#posts").innerText(),/Недоступно/);
    assert.equal(await page.locator(".reviewSummary").count(),0);
    assert(times.some(t=>t.task==="window"&&t.mode==="review"&&!t.trial&&!t.device&&!t.references));
    assert(!controls.some(c=>c.action==="incomplete"));
    assert.equal(decisions.length,start);
    await page.getByRole("button",{name:"Отчёт",exact:true}).click();
    const section=page.locator(".feedPanel details").first();
    await section.locator("summary").click();
    assert.match(await section.innerText(),/Разобрано 2 события/);
    assert.deepEqual(errors,[]);
    console.log("Window summary and report",width);
  }finally{await page.close()}
}
async function skipWindow(browser){
  const {page,click,report,controls,errors,answers,decisions}=await fixture(browser,375);
  try{
    report.window=true;
    await click('[data-mode="review"]');
    await page.waitForSelector(".reviewSummary");
    const start=decisions.length;
    const skip=page.getByRole("button",{name:"Пропустить разбор",exact:true});
    assert.match(await page.locator(".reviewSummary").innerText(),/Оценки сохранятся/);
    report.rejectConfirmation=true;
    await skip.click();
    await page.getByRole("button",{name:"Обновить",exact:true}).waitFor();
    assert.equal(await page.locator("#posts article").count(),0);
    report.rejectConfirmation=false;
    await page.getByRole("button",{name:"Обновить",exact:true}).click();
    await skip.click();
    await skip.waitFor({state:"detached"});
    await page.waitForSelector(".reviewNext");
    assert.deepEqual(controls.at(-1),{action:"skip_window",day:"2027-01-02"});
    assert.match(await page.locator("#posts").innerText(),/Разбор пропущен/);
    assert.doesNotMatch(await page.locator("#posts").innerText(),/Недоступно/);
    await click("#reloadFeed");
    await page.waitForSelector(".reviewNext");
    assert.match(await page.locator("#posts").innerText(),/Разбор пропущен/);
    assert.equal(await skip.count(),0);
    assert.deepEqual(answers,[]);
    assert.equal(decisions.length,start);
    assert.deepEqual(errors,[]);
    console.log("Skip window, 409 and reopen");
  }finally{await page.close()}
}
async function incompleteTime(browser,abort=false){
  const {page,click,report,times,controls,timeFailures,errors}=await fixture(browser,375);
  let release;
  const gate=new Promise(resolve=>{release=resolve});
  try{
    report.trial={id:"timing-test",mode:"selected",status:"reading"};
    report.failNotice=abort;
    await click('[data-mode="selected"]');
    await page.waitForSelector("#feedNotice button");
    const interval=seconds=>page.evaluate(n=>{activeSeconds=n;flushActivity()},seconds);
    const first=page.waitForResponse(r=>r.url().endsWith("/api/pilot/time"));
    await interval(15);
    assert.equal((await first).status(),200);
    timeFailures.push({wait:gate,status:500,abort});
    const second=page.waitForRequest(r=>r.url().endsWith("/api/pilot/time"));
    await interval(7);
    await second;
    await page.getByRole("button",{name:"Завершить порцию"}).click();
    await wait(150);
    assert(!controls.some(c=>c.action==="finish"),"finish must wait for the outstanding interval");
    release();
    await page.waitForFunction(()=>!document.querySelector("#feedNotice").textContent.includes("Завершить"));
    assert.deepEqual(times.map(t=>t.seconds),[15,7]);
    assert(controls.some(c=>c.action==="incomplete"&&c.trial==="timing-test"));
    assert(controls.some(c=>c.action==="finish"&&c.incomplete===true));
    assert.equal(await page.evaluate(()=>localStorage.getItem("hub.pilot.incomplete.timing-test")),"true");
    report.trial.status="due";
    await page.reload();
    await click("#news");
    await click('[data-mode="review"]');
    await page.getByRole("button",{name:"Отчёт",exact:true}).click();
    await page.getByRole("button",{name:"Не знаю",exact:true}).click();
    await page.waitForFunction(()=>document.querySelector(".feedPanel").textContent.includes("Остановить сравнение"));
    assert(controls.some(c=>c.action==="followup"&&c.incomplete===true&&c.minutes===null));
    assert.deepEqual(errors,[]);
    console.log("Incomplete timing",abort?"abort":"500");
  }finally{release();await page.close()}
}
async function interruptedTiming(browser){
  const {page,click,report,controls,timeFailures,errors}=await fixture(browser,375);
  let release;
  const gate=new Promise(resolve=>{release=resolve});
  try{
    report.trial={id:"reloaded-trial",mode:"selected",status:"reading"};
    report.failNotice=true;
    await click('[data-mode="selected"]');
    await page.waitForSelector("#feedNotice button");
    timeFailures.push({wait:gate});
    const pending=page.waitForRequest(r=>r.url().endsWith("/api/pilot/time"));
    await page.evaluate(()=>{activeSeconds=5;flushActivity()});
    await pending;
    await page.reload();
    release();
    await click("#news");
    await page.getByRole("button",{name:"Завершить порцию"}).click();
    await page.waitForFunction(()=>!document.querySelector("#feedNotice").textContent.includes("Завершить"));
    assert(controls.some(c=>c.action==="finish"&&c.trial==="reloaded-trial"&&c.incomplete===true));
    assert.deepEqual(errors,[]);
    console.log("Reload with outstanding timing");
  }finally{release();await page.close()}
}
async function trialDevice(browser){
  const phone=await fixture(browser,375);
  const desktop=await fixture(browser,1280);
  try{
    await phone.click('[data-mode="review"]');
    await phone.page.getByRole("button",{name:"Отчёт",exact:true}).click();
    await phone.page.getByRole("button",{name:"Начать измерение"}).waitFor();
    assert.match(await phone.page.locator(".feedPanel").innerText(),/одном устройстве/);
    await phone.page.getByRole("button",{name:"Начать измерение"}).click();
    await phone.page.getByRole("button",{name:"Завершить порцию"}).waitFor();
    const start=phone.controls.find(c=>c.action==="start");
    assert.match(start.device,/^[a-f0-9]{32}$/);
    await phone.page.reload();
    await phone.click("#news");
    await phone.page.getByRole("button",{name:"Завершить порцию"}).waitFor();
    await phone.page.evaluate(()=>{activeSeconds=5;flushActivity()});
    await phone.page.getByRole("button",{name:"Завершить порцию"}).click();
    await phone.page.waitForFunction(()=>!document.querySelector("#feedNotice").textContent.includes("Завершить"));
    assert.equal(phone.times.at(-1).device,start.device);
    assert.equal(phone.controls.find(c=>c.action==="finish").device,start.device);
    phone.report.failNotice=true;
    phone.timeFailures.push({abort:true});
    await phone.page.evaluate(()=>{activeSeconds=5;flushActivity()});
    await phone.page.waitForFunction(()=>localStorage.getItem("hub.pilot.incomplete.trial1")==="true");
    desktop.report.trial={...phone.report.trial,status:"due"};
    await desktop.click('[data-mode="review"]');
    await desktop.page.getByRole("button",{name:"Отчёт",exact:true}).click();
    await desktop.page.getByRole("button",{name:"Не знаю",exact:true}).waitFor();
    assert.match(await desktop.page.locator(".feedPanel").innerText(),/другом устройстве/);
    await desktop.page.getByRole("button",{name:"Не знаю",exact:true}).click();
    await desktop.page.waitForFunction(()=>document.querySelector(".feedPanel").textContent.includes("Остановить сравнение"));
    assert.equal(desktop.controls.at(-1).device,null);
    assert(phone.requests.every(r=>!r.params.has("device")&&!r.params.toString().includes(start.device)));
    assert(phone.requests.every(r=>!JSON.stringify(r.body)?.includes(start.device)||["/api/pilot/time","/api/feed/control"].includes(r.q)));
    assert.deepEqual(phone.errors,[]);
    assert.deepEqual(desktop.errors,[]);
    console.log("Per-trial device, reload and follow-up on a separate profile");
  }finally{await phone.page.close();await desktop.page.close()}
}
async function expiredTiming(browser,status){
  const {page,click,report,times,controls,errors}=await fixture(browser,375);
  try{
    report.trial={id:"expired",mode:"selected",status,until:Math.floor(Date.now()/1000)-1};
    await click('[data-mode="all"]');
    await page.waitForSelector("#feedNotice button");
    await page.locator("#scroll").hover();
    await page.mouse.wheel(0,100);
    await page.waitForFunction(()=>activeSeconds>0);
    const sent=page.waitForResponse(r=>r.url().endsWith("/api/pilot/time"));
    await page.evaluate(()=>{activeSeconds=4;flushActivity()});
    await sent;
    await page.reload();
    assert.deepEqual(times,[{mode:"all",seconds:4}]);
    assert(!controls.some(c=>c.action==="incomplete"));
    assert.equal(await page.evaluate(()=>localStorage.getItem("hub.pilot.incomplete.expired")),null);
    assert.deepEqual(errors,[]);
    console.log("Expired timing",status);
  }finally{await page.close()}
}
async function unrelatedTiming(browser,mode){
  const {page,click,report,times,controls,timeFailures,errors}=await fixture(browser,375);
  let release;
  const gate=new Promise(resolve=>{release=resolve});
  try{
    report.trial={id:"active",mode:"selected",status:"pending",until:Math.floor(Date.now()/1000)+300};
    if(mode==="saved")await click(".savePost");
    await click('[data-mode="selected"]');
    await page.waitForSelector("#feedNotice button");
    if(mode==="saved")await click("#savedPosts");
    else{
      await click("#tg");
      await page.evaluate(()=>openChat({id:"10",name:"Канал",channel:true,active:true}));
    }
    await page.waitForSelector("#posts article");
    const pending=page.waitForRequest(r=>r.url().endsWith("/api/pilot/time"));
    timeFailures.push({wait:gate,status:500});
    await page.evaluate(()=>{activeSeconds=5;flushActivity()});
    await pending;
    await page.reload();
    release();
    assert.deepEqual(times,[{mode,seconds:5}]);
    assert(!controls.some(c=>c.action==="incomplete"));
    assert.equal(await page.evaluate(()=>localStorage.getItem("hub.pilot.incomplete.active")),null);
    assert.deepEqual(errors,[]);
    console.log("Unrelated timing",mode);
  }finally{release();await page.close()}
}
async function direct(browser,task){
  const {page,requests,decisions,errors}=await fixture(browser,375,task);
  try{
    await page.waitForSelector(".reviewAnswers");
    await wait(400);
    assert(!requests.some(r=>r.q==="/api/timeline"&&r.mode!=="review"));
    assert.equal(requests.find(r=>r.q==="/api/timeline").params.get("task"),task);
    assert.deepEqual(decisions,[]);
    assert.deepEqual(errors,[]);
    console.log("Direct",task);
  }finally{await page.close()}
}
(async()=>{
  const browser=await chromium.launch({headless:true,channel:"chrome"});
  try{
    const widths=process.argv[2]?[+process.argv[2]]:[320,375,390,480,768,1280];
    for(const width of widths){
      await test(browser,width);
      await windowSummary(browser,width);
    }
    if(widths.includes(375)){
      await failures(browser);
      for(const label of ["seen","exposed"])await lateReadConflict(browser,label);
      await earlierRecommendations(browser);
      await reviewTime(browser);
      await skipWindow(browser);
      await incompleteTime(browser);
      await incompleteTime(browser,true);
      await interruptedTiming(browser);
      await trialDevice(browser);
      for(const status of ["due","pending"])await expiredTiming(browser,status);
      for(const mode of ["telegram","saved"])await unrelatedTiming(browser,mode);
    }
    for(const task of ["check","help"])await direct(browser,task);
  }
  finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
