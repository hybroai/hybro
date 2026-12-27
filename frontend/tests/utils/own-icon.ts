import { screen } from '@testing-library/react'

/** The address of the icon that stands for an agent beside its name; undefined when only the robot does. */
export function iconBeside(name: string): string | undefined {
  let place: Element | null = screen.getAllByText(name, { ignore: 'option' })[0]
  while (place && !place.querySelector('img')) place = place.parentElement
  return place?.querySelector('img[crossorigin]')?.getAttribute('src') ?? undefined
}
