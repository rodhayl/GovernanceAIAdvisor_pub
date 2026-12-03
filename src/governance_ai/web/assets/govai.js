function govaiTheme(value){document.documentElement.dataset.bsTheme=value;if(document.body){document.body.dataset.bsTheme=value}try{localStorage.setItem('govai-theme',value)}catch(e){}document.querySelectorAll('.gov-theme select').forEach(function(el){el.value=value})}
document.addEventListener('DOMContentLoaded',function(){govaiTheme(document.documentElement.dataset.bsTheme||'light')});
