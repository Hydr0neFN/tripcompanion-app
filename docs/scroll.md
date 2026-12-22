**English** · [繁體中文](scroll.zh-TW.md)

# Scrolling rules

Scrolling belongs to the browser. There is no scroll snap, no glide after release and no automatic expansion. An earlier version locked one card at an anchor line; a short swipe then sprang back to its start and the page kept moving after every release, so it was removed on 2026-12-21.

1. **No card changes height during a scroll,** including a scroll that the page starts. Cards open and close only on a tap or a jump.
2. **A tap opens a card in place.** The top of the card does not move. Several cards can stay open. The current event is open by default.
3. **Focus is only a label.** An `IntersectionObserver` on a 4 px band below the header sets the header date, the date rail and the state of the 現在 button. It changes no layout.
4. **All jumps use `jumpToCard()`** (現在, date rail, overview, deep links). It opens the target at once, compensates the shift in the same frame, then goes there: directly if the target is more than 2.5 screens away, smoothly if nearer. Afterwards it checks the landing position again. `scrollend` must check that the target arrived, because the compensation fires its own `scrollend`. The observer lock is released late, because queued callbacks would move the focus to a neighbour.
5. **Touch always wins.** `touchstart` or `wheel` cancels a jump in flight.
6. **When the current event changes,** the page follows only if it rests on the old one and nobody touched it for 60 s.

[Back to the README](../README.md)
