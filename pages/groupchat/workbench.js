export function setupWorkbench({request,currentChat,jump,refresh}) {
  const el=(tag,text='')=>{const e=document.createElement(tag);e.textContent=text;return e;};
  const btn=(text,fn)=>{const b=el('button',text); b.onclick=fn;return b;};
  const dlg=el('dialog');dlg.className='gc-wb'; document.body.append(dlg);
  const heading=el('h2'),status=el('p'),box=el('div');
  dlg.append(btn('关闭',()=>dlg.close()),heading,status,box);
  let scope,serial=0;
  function active(id){const c=currentChat();return dlg.open && id===serial && c?.bot===scope.bot && c?.kind===scope.kind && c?.openid===scope.chat;}
  async function sync(patch){
    const id=++serial;
    status.textContent='处理中…';box.inert=true;
    try {
      const result=await request(patch?'preferences':'workbench',{...scope,...patch},!!patch);
      if(!active(id))return;
      const data=result.data??result;
      status.textContent=data.takeover?'人工接管中 · AI 已静默':(data.takeover_until?`人工接管至 ${new Date(data.takeover_until*1000).toLocaleString()}`:'默认 AI 回复');
      const bar=el('div');
      bar.append(btn(data.takeover?'恢复 AI 回复':'开启人工接管',()=>sync({takeover:!data.takeover})));
      for(const n of [5,15,30,60])bar.append(btn(`${n} 分钟`,()=>sync({takeover_minutes:n})));
      if(data.takeover_until)bar.append(btn('取消定时',()=>sync({takeover_minutes:0})));
      const note=el('textarea');note.placeholder='仅后台可见的备注';note.value=data.note;note.maxLength=500;
      const replies=el('textarea');replies.value=data.replies.join('\n');replies.rows=4;
      const shortcuts=el('div');
      for(const s of data.replies) shortcuts.append(btn(s,()=>{if(!active(id))return;const input=document.getElementById('input');input.setRangeText(s,input.selectionStart,input.selectionEnd,'end');input.dispatchEvent(new Event('input'));dlg.close();input.focus();}));
      box.replaceChildren(el('h3','人工接管'),el('p','仅暂停当前会话的默认 AI 回复，指令和独立插件仍可运行。每个群聊/私聊各自独立。'),bar,el('h3','会话设置'),btn(data.pinned?'取消置顶':'置顶会话',()=>sync({pinned:!data.pinned})),note,btn('保存备注',()=>sync({note:note.value})),el('h3','快捷回复 · 点击填入草稿'),shortcuts,replies,btn('保存快捷回复（每行一条）',()=>sync({replies:replies.value.split('\n').map(x=>x.trim()).filter(Boolean)})),el('h3',`收藏 · ${data.favorites.length} 条`));
      for(const mark of data.favorites) box.append(btn(new Date(mark.ts*1000).toLocaleString(),async()=>{if(active(id)&&await jump(mark.seq))dlg.close();}),btn('取消收藏',()=>sync({seq:mark.seq,favorite:false})),el('br'));
      if(patch)refresh();
    }catch(e){if(active(id))status.textContent=e.hint||'工作台暂不可用';}finally{if(active(id))box.inert=false;}
  }
  document.getElementById('extensions').append(btn('会话工作台',()=>{const c=currentChat();if(!c)return;scope={bot:c.bot,kind:c.kind,chat:c.openid};box.replaceChildren();heading.textContent=`${c.name||c.openid} · ${c.bot}`;dlg.showModal();sync();}));
}
