/** The seeded demo customers (see backend/src/bank_backend/auth.py and the README). */
export interface DemoCustomer {
  username: string
  customerId: string
}

export const DEMO_CUSTOMERS: readonly DemoCustomer[] = [
  { username: 'avery', customerId: 'cust_001' },
  { username: 'jordan', customerId: 'cust_002' },
  { username: 'riley', customerId: 'cust_003' },
  { username: 'morgan', customerId: 'cust_004' },
  { username: 'casey', customerId: 'cust_005' },
]

export function displayName(username: string): string {
  return username.charAt(0).toUpperCase() + username.slice(1)
}
