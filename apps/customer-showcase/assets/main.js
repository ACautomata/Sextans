// Progressive enhancement only: all three panels remain readable without JavaScript.
document.documentElement.classList.add("js");

const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
const panels = tabs.map((tab) => document.getElementById(tab.getAttribute("aria-controls")));
selectTab(tabs.find((tab) => tab.getAttribute("aria-selected") === "true") ?? tabs[0]);

function selectTab(selectedTab, moveFocus = false) {
  tabs.forEach((tab, index) => {
    const selected = tab === selectedTab;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    panels[index].hidden = !selected;
  });
  if (moveFocus) selectedTab.focus();
}

tabs.forEach((tab, index) => {
  tab.addEventListener("click", () => selectTab(tab));
  tab.addEventListener("keydown", (event) => {
    let nextIndex;
    if (event.key === "ArrowRight") nextIndex = (index + 1) % tabs.length;
    if (event.key === "ArrowLeft") nextIndex = (index - 1 + tabs.length) % tabs.length;
    if (event.key === "Home") nextIndex = 0;
    if (event.key === "End") nextIndex = tabs.length - 1;
    if (nextIndex === undefined) return;
    event.preventDefault();
    selectTab(tabs[nextIndex], true);
  });
});

const sectionLinks = Array.from(document.querySelectorAll(".main-nav a"));
const sections = sectionLinks
  .map((link) => document.querySelector(link.getAttribute("href")))
  .filter(Boolean);

function markCurrentSection() {
  const readingLine = Math.min(window.innerHeight * 0.32, 260);
  let current = sections[0];
  sections.forEach((section) => {
    if (section.getBoundingClientRect().top <= readingLine) current = section;
  });
  sectionLinks.forEach((link) => {
    const active = link.getAttribute("href") === `#${current.id}`;
    if (active) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  });
}

let scrollFrame = null;
window.addEventListener(
  "scroll",
  () => {
    if (scrollFrame !== null) return;
    scrollFrame = window.requestAnimationFrame(() => {
      markCurrentSection();
      scrollFrame = null;
    });
  },
  { passive: true },
);
markCurrentSection();
