(function(){
var table=document.querySelector("table#checklist");
if(!table){alert("No checklist table on this page. Open a LastSticker album page and wait until the list is visible.");return;}
function text(el){var w=document.createTreeWalker(el,NodeFilter.SHOW_TEXT),n,s="";while((n=w.nextNode()))s+=n.nodeValue.trim();return s;}
function csv(v){return /[",\r\n]/.test(v)?'"'+v.replace(/"/g,'""')+'"':v;}
var info=document.querySelector("p.big_text");
var cardAlbum=!!info&&info.textContent.indexOf("Total cards:")>-1;
var body=table.querySelector("tbody")||table,out=["No.,Title,Section,Type,Category"];
body.querySelectorAll("tr").forEach(function(tr){
var c=tr.querySelectorAll("td,th");if(c.length<4)return;
var v=[0,1,2,3].map(function(i){return text(c[i]);});
if(v[0].toLowerCase()==="no."||v[1].toLowerCase()==="title")return;
var cat=(cardAlbum||v[3].toLowerCase().indexOf("card")>-1)?"card":"sticker";
out.push(v.concat(cat).map(csv).join(","));
});
if(out.length<2){alert("The checklist table has no rows to export.");return;}
var m=location.pathname.match(/\/cards\/([^\/]+)/);
var a=document.createElement("a");
a.href=URL.createObjectURL(new Blob([out.join("\n")+"\n"],{type:"text/csv;charset=utf-8"}));
var id=m?m[1]:"checklist";
var clean=function(p){return p.replace(/\/+$/,"");};
var extended=!/\/checklist$/.test(clean(location.pathname))&&!!m&&Array.prototype.some.call(document.querySelectorAll("a[href]"),function(l){return clean(l.pathname||"")==="/cards/"+id+"/checklist";});
a.download=id+".csv";
document.body.appendChild(a);a.click();a.remove();
if(extended)alert("This album has an extended checklist, which is temporarily unavailable.");
})();
