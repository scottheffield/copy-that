from ui.model_cards import summary_wrap


def test_summary_wraps_inside_the_card_at_any_scaling():
    # A 666 px wide card (physical) on a 150% display, radio-button card.
    for scaling in (1.0, 1.25, 1.5, 2.0):
        width = int(666 * scaling)
        wrap = summary_wrap(width, scaling, pad_left=40)
        # CTk draws the text and its padding at `scaling` times their unscaled size.
        assert (wrap + 40 + 12) * scaling <= width


def test_summary_wrap_has_a_floor_for_tiny_cards():
    assert summary_wrap(50, 1.5, pad_left=12) == 150
