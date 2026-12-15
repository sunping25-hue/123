(()=>{const el=document.querySelector('#chemical-series');if(!el)return;const reduced=matchMedia('(prefers-reduced-motion:reduce)');
function seen(){const r=el.getBoundingClientRect();return r.bottom>0&&r.top<innerHeight&&r.right>0&&r.left<innerWidth}
function reveal(){if(seen()||reduced.matches)el.classList.add('is-revealed')}
function preference(){el.dataset.chemicalMotion=reduced.matches?'off':'on';if(reduced.matches)el.classList.add('is-revealed')}
if('IntersectionObserver' in window){const observer=new IntersectionObserver(entries=>{if(entries.some(entry=>entry.isIntersecting)){el.classList.add('is-revealed');observer.disconnect()}},{threshold:0,rootMargin:'80px 0px'});observer.observe(el)}else el.classList.add('is-revealed');
reduced.addEventListener('change',preference);addEventListener('scroll',reveal,{passive:true});addEventListener('resize',reveal,{passive:true});addEventListener('load',reveal);preference();reveal()})();
