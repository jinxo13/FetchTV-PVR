// The artwork page's TMDB dialog: search TMDB for a title and choose the show or movie to take its pictures from.
'use strict';

const OVERVIEW_CHARACTERS = 240;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) {
    node.textContent = text;
  }
  if (className) {
    node.className = className;
  }
  return node;
}

function shorten(text) {
  if (text.length <= OVERVIEW_CHARACTERS) {
    return text;
  }
  const cut = text.slice(0, OVERVIEW_CHARACTERS);
  return cut.slice(0, cut.lastIndexOf(' ')) + '…';
}

function hidden(name, value) {
  const input = element('input');
  input.type = 'hidden';
  input.name = name;
  input.value = value;
  return input;
}

// One search result: poster, name, year, kind, the start of its description and a button to use it
function resultItem(item, title, current, filter) {
  const li = element('li', '', item.tmdb === current ? 'chosen' : '');
  const picture = element('img');
  picture.alt = '';
  if (item.thumbnail) {
    picture.src = item.thumbnail;
  }
  li.append(picture);

  const about = element('div');
  const heading = element('strong', item.name + (item.year ? ` (${item.year})` : ''));
  about.append(heading, ' ', element('small', `${item.media === 'tv' ? 'Show' : 'Movie'} · ${item.match}% match`));
  if (item.original && item.original.toLowerCase() !== item.name.toLowerCase()) {
    about.append(element('p', item.original));
  }
  if (item.overview) {
    about.append(element('p', shorten(item.overview)));
  }
  li.append(about);

  if (item.tmdb === current) {
    li.append(element('b', 'In use'));
  } else {
    const form = element('form');
    form.method = 'post';
    form.action = '/artwork';
    form.append(hidden('title', title), hidden('reference', item.tmdb), hidden('q', filter));
    const use = element('button', 'Use this');
    use.name = 'action';
    use.value = 'set';
    form.append(use);
    li.append(form);
  }
  return li;
}

function setUp() {
  const dialog = document.getElementById('pick');
  const search = document.getElementById('search');
  const status = document.getElementById('status');
  const results = document.getElementById('results');
  const footer = dialog.querySelector('form.footer');
  const filter = footer.elements.q.value;
  let chosen = { title: '', tmdb: '' };

  async function find(query) {
    results.replaceChildren();
    status.textContent = 'Searching…';
    try {
      const response = await fetch('/artwork/search.json?' + new URLSearchParams({ q: query, title: chosen.title }));
      const answer = await response.json();
      if (!response.ok) {
        status.textContent = answer.error || 'TMDB did not answer.';
        return;
      }
      status.textContent = answer.results.length ? '' : 'Nothing found. Try other words, such as a shorter title.';
      results.append(...answer.results.map(item => resultItem(item, chosen.title, chosen.tmdb, filter)));
    } catch {
      status.textContent = 'The search failed. Try again.';
    }
  }

  for (const button of document.querySelectorAll('button.pick')) {
    button.addEventListener('click', () => {
      chosen = { title: button.dataset.title, tmdb: button.dataset.tmdb };
      document.getElementById('pick-heading').textContent = 'Search TMDB: ' + chosen.title;
      footer.elements.title.value = chosen.title;
      document.getElementById('automatic').hidden = !button.dataset.chosen;
      search.elements.q.value = chosen.title;
      dialog.showModal();
      find(chosen.title);
    });
  }
  search.addEventListener('submit', event => {
    event.preventDefault();
    find(search.elements.q.value);
  });
  document.getElementById('close').addEventListener('click', () => dialog.close());
}

document.addEventListener('DOMContentLoaded', setUp);
