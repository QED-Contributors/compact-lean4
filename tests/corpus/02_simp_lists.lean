import Mathlib

def myDouble (n : ℕ) : ℕ := n + n

@[simp] theorem myDouble_zero : myDouble 0 = 0 := rfl

@[simp] theorem myDouble_succ (n : ℕ) : myDouble (n + 1) = myDouble n + 2 := by
  unfold myDouble; omega

theorem corpus_simp_lists (xs ys : List ℕ) :
    (xs ++ ys).reverse.map myDouble = ys.reverse.map myDouble ++ xs.reverse.map myDouble := by
  simp

theorem corpus_simp_custom (n : ℕ) : myDouble (n + 0) = myDouble n := by
  simp
