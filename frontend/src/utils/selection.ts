// The Scanner's selection: file paths, and folder paths ending in "/" that
// stand for everything under them (a title, a season, a whole media folder).
type Folder = { path: string; file_count?: number; is_file?: boolean };
type LoadedFiles = (folder: string) => string[] | undefined;

// Whether `path` is selected: itself, or through a folder above it. Every
// folder above is looked up, since a selected folder can hold another one.
export function covers(selection: Set<string>, path: string): boolean {
  if (selection.has(path)) return true;
  for (let i = path.indexOf("/"); i !== -1; i = path.indexOf("/", i + 1)) {
    if (selection.has(path.slice(0, i + 1))) return true;
  }
  return false;
}

// What stays ticked when one item is unticked under "Select all" (v0.10.0).
// For every other folder, the branch where its path leaves the unticked
// item's — another show, another season of the same show — so a row at any
// level (the filtered tree's titles, the poster cards, a season) stays
// ticked: the selection was every folder's own path, which didn't cover the
// titles above them, so every other title showed unticked. The server applies
// the filters to these paths. A folder above the unticked item keeps its own
// files when they're loaded (`loadedFiles`), else they go with it.
export function selectAllExcept(
  path: string,
  folders: Folder[],
  loadedFiles: LoadedFiles,
): Set<string> {
  const next = new Set<string>();
  const target = path.split("/").filter(Boolean);
  const unticked = (p: string) => p === path || (path.endsWith("/") && p.startsWith(path));
  for (const folder of folders) {
    const parts = folder.path.split("/").filter(Boolean);
    let common = 0;
    while (common < parts.length && common < target.length && parts[common] === target[common]) common++;
    if (unticked(folder.is_file ? folder.path : folder.path + "/")) continue;
    if (common < parts.length) {
      // Its own branch: up to and including where it leaves the unticked path.
      const branch = "/" + parts.slice(0, common + 1).join("/");
      next.add(folder.is_file && common === parts.length - 1 ? branch : branch + "/");
    } else {
      // A folder above the unticked item: its own files, one by one.
      for (const file of loadedFiles(folder.path) ?? []) {
        if (!unticked(file)) next.add(file);
      }
    }
  }
  return next;
}

// "Select all" while the list is searched (`words`, lower-case, matched
// anywhere in the path): the titles it shows, not everything in the filter.
// Each as the highest folder that has all the words itself, so everything
// under it is a match and a show counts as ticked, not only its seasons.
export function selectSearched(folders: Folder[], words: string[]): Set<string> {
  const next = new Set<string>();
  for (const folder of folders) {
    const parts = folder.path.split("/").filter(Boolean);
    for (let i = 1; i <= parts.length; i++) {
      const branch = "/" + parts.slice(0, i).join("/");
      if (!words.every(w => branch.toLowerCase().includes(w))) continue;
      next.add(folder.is_file && i === parts.length ? branch : branch + "/");
      break;
    }
  }
  return next;
}

export function tick(selection: Set<string>, path: string): Set<string> {
  if (covers(selection, path)) return selection;
  const next = new Set<string>();
  for (const p of selection) {
    if (!(path.endsWith("/") && p.startsWith(path))) next.add(p);
  }
  return next.add(path);
}

// Selected through a folder above it (after Select all and one untick, every
// other media folder is one entry), an item leaves by that folder being
// replaced with the rest of what's in it.
export function untick(
  selection: Set<string>, path: string, folders: Folder[], loadedFiles: LoadedFiles,
): Set<string> {
  const next = new Set<string>();
  for (const p of selection) {
    if (p === path || (path.endsWith("/") && p.startsWith(path))) continue;
    if (p.endsWith("/") && path.startsWith(p)) {
      const inside = folders.filter(f => (f.path + "/").startsWith(p));
      for (const rest of selectAllExcept(path, inside, loadedFiles)) next.add(rest);
    } else {
      next.add(p);
    }
  }
  return next;
}

// A click on an item's checkbox: the opposite of what it shows.
export function toggle(
  selection: Set<string>, path: string, folders: Folder[], loadedFiles: LoadedFiles,
): Set<string> {
  return covers(selection, path) ? untick(selection, path, folders, loadedFiles) : tick(selection, path);
}

// How many files are selected. A loose file in a media folder has an entry of
// its own (is_file) beside the folder's, which counts it already.
export function countFiles(selection: Set<string>, folders: Folder[]): number {
  let count = 0;
  for (const p of selection) if (!p.endsWith("/")) count += 1;
  for (const f of folders) {
    if (!f.is_file && covers(selection, f.path + "/")) count += f.file_count ?? 0;
  }
  return count;
}
