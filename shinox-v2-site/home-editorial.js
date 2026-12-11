/* Restrained 05/06 motion; no scroll loop, no motion outside the viewport. */
(()=>{
 const sections=[...document.querySelectorAll('#news.home-editorial-story,#cases.home-editorial-story')];if(!sections.length)return;
 const reduced=matchMedia('(prefers-reduced-motion: reduce)'),visible=new Set();
 function activity(){sections.forEach(section=>{section.dataset.editorialActive=String(visible.has(section)&&!document.hidden&&!reduced.matches)})}
 function reveal(section){section.classList.add('is-revealed');visible.add(section)}
 function seen(section){const r=section.getBoundingClientRect();return r.bottom>0&&r.top<innerHeight&&r.right>0&&r.left<innerWidth}
 function rescue(){sections.forEach(section=>{if(seen(section))reveal(section)});activity()}
 function preference(){sections.forEach(section=>{section.dataset.editorialMotion=reduced.matches?'off':'on';if(reduced.matches)section.classList.add('is-revealed')});activity()}
 if('IntersectionObserver' in window){
  const observer=new IntersectionObserver(entries=>{entries.forEach(entry=>{if(entry.isIntersecting)reveal(entry.target);else visible.delete(entry.target)});activity()},{threshold:0,rootMargin:'80px 0px'});
  sections.forEach(section=>observer.observe(section));
 }else sections.forEach(reveal);
 reduced.addEventListener('change',preference);document.addEventListener('visibilitychange',activity);preference();
 addEventListener('scroll',rescue,{passive:true});addEventListener('resize',rescue,{passive:true});addEventListener('load',rescue);rescue();
})();
