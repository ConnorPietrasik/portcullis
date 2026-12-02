// Gen-domain constants shared by the composer (views/Gen.tsx) and the mask
// painter (views/MaskEditor.tsx).

/** The per-picture/mask input cap (gen_jobs.EDIT_INPUT_MAX_BYTES) — a too-big
 *  upload is refused at read time so it never costs a slot start to fail. */
export const SRC_MAX_BYTES = 16 * 1024 * 1024

/** The source-clip cap (gen_jobs.CLIP_MAX_BYTES) — a v2v job's input. */
export const SRC_CLIP_MAX_BYTES = 32 * 1024 * 1024
