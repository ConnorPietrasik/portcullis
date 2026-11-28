// Gen-domain constants shared by the composer (views/Gen.tsx) and the mask
// painter (views/MaskEditor.tsx).

/** The per-picture/mask input cap (gen_jobs.EDIT_INPUT_MAX_BYTES) — a too-big
 *  upload is refused at read time so it never costs a slot start to fail. */
export const SRC_MAX_BYTES = 16 * 1024 * 1024
