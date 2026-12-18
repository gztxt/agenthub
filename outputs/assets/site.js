/* 站点交互：移动端菜单 / 代码复制 / 模块检索 / 当前页高亮 */
(function () {
  // 当前页高亮
  var page = document.body.getAttribute('data-page');
  if (page) {
    var links = document.querySelectorAll('.nav a');
    for (var i = 0; i < links.length; i++) {
      if (links[i].getAttribute('data-for') === page) links[i].classList.add('on');
    }
  }

  // 移动端菜单
  var btn = document.querySelector('.menu-btn');
  if (btn) {
    btn.addEventListener('click', function () {
      document.body.classList.toggle('menu-open');
      btn.setAttribute('aria-expanded', document.body.classList.contains('menu-open') ? 'true' : 'false');
    });
  }
  var scrim = document.querySelector('.scrim');
  if (scrim) {
    scrim.addEventListener('click', function () { document.body.classList.remove('menu-open'); });
  }
  var navLinks = document.querySelectorAll('.nav a');
  for (var j = 0; j < navLinks.length; j++) {
    navLinks[j].addEventListener('click', function () { document.body.classList.remove('menu-open'); });
  }

  // 代码复制
  var copies = document.querySelectorAll('.copy');
  for (var k = 0; k < copies.length; k++) {
    copies[k].addEventListener('click', function () {
      var block = this.closest('.code');
      var pre = block ? block.querySelector('pre') : null;
      if (!pre) return;
      var text = pre.innerText.replace(/\u00a0/g, ' ');
      var self = this;
      var done = function () {
        var old = self.textContent;
        self.textContent = '已复制';
        self.classList.add('done');
        setTimeout(function () { self.textContent = old; self.classList.remove('done'); }, 1400);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, function () { fallback(text, done); });
      } else {
        fallback(text, done);
      }
    });
  }

  function fallback(text, done) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); done(); } catch (e) { /* 静默失败，保留原文 */ }
    document.body.removeChild(ta);
  }

  // 功能模块检索
  var input = document.getElementById('modFilter');
  if (input) {
    var cards = Array.prototype.slice.call(document.querySelectorAll('[data-mod]'));
    var groups = Array.prototype.slice.call(document.querySelectorAll('[data-mod-group]'));
    var count = document.getElementById('modCount');
    var empty = document.getElementById('modEmpty');

    var apply = function () {
      var q = input.value.trim().toLowerCase();
      var shown = 0;
      cards.forEach(function (card) {
        var hay = (card.getAttribute('data-tags') || '') + ' ' + card.textContent;
        var hit = !q || hay.toLowerCase().indexOf(q) !== -1;
        card.style.display = hit ? '' : 'none';
        if (hit) shown++;
      });
      groups.forEach(function (g) {
        var any = Array.prototype.some.call(g.querySelectorAll('[data-mod]'), function (c) {
          return c.style.display !== 'none';
        });
        g.style.display = any ? '' : 'none';
      });
      if (count) count.textContent = q ? shown + ' / ' + cards.length + ' 个匹配' : cards.length + ' 个模块';
      if (empty) empty.style.display = shown ? 'none' : 'block';
    };
    input.addEventListener('input', apply);
    apply();
  }

  // 窄屏表格横向滚动提示
  var wraps = document.querySelectorAll('.table-wrap');
  var markScroll = function () {
    for (var n = 0; n < wraps.length; n++) {
      var w = wraps[n];
      var prev = w.previousElementSibling;
      var hasHint = prev && prev.classList.contains('table-scroll-hint');
      var need = w.scrollWidth > w.clientWidth + 2;
      if (need && !hasHint) {
        var p = document.createElement('p');
        p.className = 'table-scroll-hint';
        p.textContent = '← 左右滑动查看完整表格 →';
        w.parentNode.insertBefore(p, w);
      } else if (!need && hasHint) {
        prev.parentNode.removeChild(prev);
      }
    }
  };
  if (wraps.length) {
    markScroll();
    var rt;
    window.addEventListener('resize', function () {
      clearTimeout(rt);
      rt = setTimeout(markScroll, 150);
    });
  }
})();